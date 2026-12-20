"use client";

import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { chronologyInstant, compactChronologyDate } from "../lib/chronologyTime";
import { indexTimelineRanges, timeBound, timelineLabelCandidates, timelineRangeBounds,
  timelineRangesBetween, timelineRenderWindow } from "../lib/chronologyTimelinePresentation";
import { useI18n } from "../lib/i18n";
import useTimelineCameraEvents from "../lib/useTimelineCameraEvents";
import { promoteExportTracks } from "../lib/archiveExportSelection";
import { eventLabelKey } from "../lib/cameraEvents";
import { clusterTimelineEventSlice, eventWorkspaceCopy, formatEventFeedTimestamp } from "../lib/eventWorkspace";
import EventWorkspacePhoto, { EventFeedButton } from "./EventWorkspacePhoto";

import { TIMELINE_ZOOM_KEYS, FULLSCREEN_TIMELINE_ZOOM_KEYS, timelineScale, timelineAxis, recordingRangeTarget } from "../lib/chronologyTimelineScale";

const DRAG_THRESHOLD_PX = 4;
const MAX_VISIBLE_TRACKS = 5;
const NO_EVENT_CAMERAS = [];

export default function ChronologyTimeline({
  currentTs,
  committedTs,
  productTimezone,
  zoomKey,
  onZoomOut,
  onZoomIn,
  onPreviewTime,
  onDragStart,
  onDragEnd,
  onSelectTime,
  rangesByCamera,
  selectedCameraIds,
  cameraNames,
  currentTimeLabel,
  committedTimeLabel,
  currentClock,
  toolbar,
  isPreviewing = false,
  rangesLoading = false,
  rangesError = false,
  compact = false,
  fullscreen = false,
  seekLabel,
  exportPreview,
  exportCameraIds,
}) {
  const { t, locale } = useI18n();
  const copy = eventWorkspaceCopy(locale);
  const rootRef = useRef(null);
  const frameRef = useRef(null);
  const axisRef = useRef(null);
  const tracksRef = useRef(null);
  const trackViewportRef = useRef(null);
  const normalTrackScroll = useRef(0);
  const beforeExportScroll = useRef(null);
  const dragStateRef = useRef(null);
  const pointerDownRef = useRef(null);
  const selectTimeRef = useRef(null);
  pointerDownRef.current = handlePointerDown;
  selectTimeRef.current = onSelectTime;
  const [dragging, setDragging] = useState(false);
  const [axisWidth, setAxisWidth] = useState(0);
  const [eventPreview, setEventPreview] = useState(null);
  const [exportHeight, setExportHeight] = useState(0);
  useEffect(() => {
    const axis = axisRef.current;
    if (!axis) return;
    const measure = () => setAxisWidth(axis.getBoundingClientRect().width);
    measure();
    const observer = typeof ResizeObserver !== "undefined" ? new ResizeObserver(measure) : null;
    observer?.observe(axis);
    window.addEventListener("resize", measure);
    return () => { observer?.disconnect(); window.removeEventListener("resize", measure); };
  }, []);

  const zoom = timelineScale(exportPreview?.zoomKey || zoomKey);
  const zoomKeys = fullscreen ? FULLSCREEN_TIMELINE_ZOOM_KEYS : TIMELINE_ZOOM_KEYS;
  const centerMs = exportPreview?.centerMs ?? currentTs?.getTime() ?? Date.now();
  const spanMs = zoom.hours * 3600000;
  const startMs = centerMs - spanMs / 2;
  const endMs = centerMs + spanMs / 2;
  const { base, paddedEnd, center, padding, shiftPct } = timelineRenderWindow(centerMs, spanMs);
  const cameraKeyList = selectedCameraIds.map(String).join(",");
  const { events: cameraEvents, truncated, failed: markersFailed, retry: retryMarkers } = useTimelineCameraEvents(fullscreen ? NO_EVENT_CAMERAS : selectedCameraIds, centerMs, zoom.hours);
  const eventMarkers = useMemo(() => cameraEvents.map(event => ({ ...event, ms: chronologyInstant(event.timestamp_utc).getTime() }))
    .filter(event => Number.isFinite(event.ms)).sort((a, b) => a.ms - b.ms), [cameraEvents]);
  const eventLanes = useMemo(() => {
    const lanes = new Map();
    for (const event of eventMarkers) {
      const key = String(event.camera_id);
      if (!lanes.has(key)) lanes.set(key, []);
      lanes.get(key).push(event);
    }
    return lanes;
  }, [eventMarkers]);
  const committedMs = committedTs ? committedTs.getTime() : Number.NaN;
  const scrollTracks = !fullscreen && selectedCameraIds.length > MAX_VISIBLE_TRACKS;
  const exportTrackKey = exportCameraIds?.join(",") || "";
  const pickedTracks = new Set(exportCameraIds?.map(String) || []);
  const trackOrder = promoteExportTracks(selectedCameraIds, exportCameraIds);
  const exportBox = exportPreview ? { left: `${(exportPreview.start - startMs) / spanMs * 100}%`,
    width: `${(exportPreview.end - exportPreview.start) / spanMs * 100}%` } : null;
  useLayoutEffect(() => {
    if (!scrollTracks) return;
    const frame = frameRef.current, viewport = trackViewportRef.current, tracks = tracksRef.current;
    const fifth = tracks?.children[MAX_VISIBLE_TRACKS - 1];
    if (!frame || !viewport || !fifth) return;
    const measure = () => {
      const padding = parseFloat(getComputedStyle(tracks).paddingBottom) || 0;
      const height = fifth.getBoundingClientRect().bottom - tracks.getBoundingClientRect().top + padding;
      if (height <= 0) return;
      viewport.style.setProperty("--chronology-visible-track-height", `${height}px`);
      // The ruler, playhead and intervals must all end at the same x.
      frame.style.setProperty("--chronology-track-gutter", `${viewport.offsetWidth - viewport.clientWidth}px`);
    };
    const observer = new ResizeObserver(measure);
    observer.observe(tracks); observer.observe(viewport);
    measure();
    return () => {
      observer.disconnect();
      viewport.style.removeProperty("--chronology-visible-track-height");
      frame.style.removeProperty("--chronology-track-gutter");
    };
  }, [scrollTracks, selectedCameraIds.length]);

  useLayoutEffect(() => {
    const viewport = trackViewportRef.current;
    if (!scrollTracks || !viewport) {
      if (!exportTrackKey) beforeExportScroll.current = null;
      return;
    }
    if (exportTrackKey) {
      if (beforeExportScroll.current === null) beforeExportScroll.current = normalTrackScroll.current;
      viewport.scrollTop = 0;
    } else if (beforeExportScroll.current !== null) {
      viewport.scrollTop = beforeExportScroll.current;
      normalTrackScroll.current = viewport.scrollTop;
      beforeExportScroll.current = null;
    }
  }, [scrollTracks, exportTrackKey]);

  useLayoutEffect(() => {
    if (!exportPreview || !rootRef.current) return;
    const root = rootRef.current, tracks = tracksRef.current, axis = axisRef.current, viewport = trackViewportRef.current;
    const measure = () => {
      const last = tracks?.lastElementChild || axis;
      if (last && axis) setExportHeight(Math.max(0,
        (scrollTracks && viewport ? viewport : last).getBoundingClientRect().bottom - axis.getBoundingClientRect().top));
    };
    const observer = new ResizeObserver(measure);
    observer.observe(root); observer.observe(axis);
    if (viewport) observer.observe(viewport);
    measure();
    return () => observer.disconnect();
  }, [Boolean(exportPreview), cameraKeyList, scrollTracks]);

  const axisMarks = useMemo(() => timelineAxis(center, { ...zoom, hours: zoom.hours + padding / 3600000 }, productTimezone)
    .axisMarks.map(mark => ({ ...mark, leftPct: (mark.ms - base) / spanMs * 100 })),
    [center, zoom, productTimezone, padding, base, spanMs]);
  const majorMarks = useMemo(() => axisMarks.filter(mark => mark.isMajor && mark.tickLabel), [axisMarks]);
  const labelMarginMs = axisWidth > 0 ? spanMs * 28 / axisWidth : spanMs;
  const labelFirst = timeBound(majorMarks, startMs + labelMarginMs, mark => mark.ms);
  const labelEnd = timeBound(majorMarks, endMs - labelMarginMs, mark => mark.ms, true);
  const labeledMarks = useMemo(() => timelineLabelCandidates(majorMarks, axisWidth, spanMs, labelFirst, labelEnd),
    [majorMarks, axisWidth, spanMs, labelFirst, labelEnd]);
  const axisLayer = useMemo(() => axisMarks.map((mark) => (
    <div key={`${mark.ms}-${mark.isMajor ? "major" : "minor"}`}
      className={`chronologyTimelineAxisMark ${mark.isMajor ? "major" : "minor"}`} style={{ left: `${mark.leftPct}%` }}>
      <div className="chronologyTimelineAxisLine" />
      {labeledMarks.has(mark.ms) && (
        <div className={`chronologyTimelineAxisLabel ${mark.tickLabel.multiline ? "multiline" : ""}`}>
          <span>{mark.tickLabel.primary}</span>
          {mark.tickLabel.secondary ? <span>{mark.tickLabel.secondary}</span> : null}
        </div>
      )}
    </div>
  )), [axisMarks, labeledMarks]);

  const committedLeftPct = Number.isFinite(committedMs)
    ? ((committedMs - startMs) / (endMs - startMs)) * 100
    : Number.NaN;
  const showCommittedMarker =
    (isPreviewing || exportPreview) &&
    Number.isFinite(committedLeftPct) &&
    committedLeftPct >= 0 &&
    committedLeftPct <= 100 &&
    (Boolean(exportPreview) || Math.abs(committedLeftPct - 50) > 0.6);
  const hasSelectedCameras = selectedCameraIds.length > 0;
  const indexedRanges = useMemo(() => indexTimelineRanges(rangesByCamera), [rangesByCamera]);
  const visibleCameras = new Set(selectedCameraIds.map(String).filter(camera => {
    const [first, last] = timelineRangeBounds(indexedRanges.get(camera), startMs, endMs);
    return first < last;
  }));
  const showNoRangeState = hasSelectedCameras && !rangesLoading && !rangesError && visibleCameras.size === 0;
  const markerCopy = locale === "en" ? ["Events unavailable · Retry", "Latest 5000 events · Narrow interval"]
    : locale?.startsWith("zh") ? ["事件不可用 · 重试", "仅最近 5000 个事件 · 请缩短时段"]
    : ["Метки не загружены · Повторить", "Последние 5000 событий · Сократите интервал"];
  const markerStatus = markersFailed ? markerCopy[0] : truncated ? markerCopy[1] : "";
  const archiveStatus = rangesError ? "Диапазоны архива сейчас недоступны"
    : showNoRangeState ? "Нет архивных диапазонов в выбранном окне" : "";
  const rangeLayers = useMemo(() => new Map(cameraKeyList.split(",").filter(Boolean).map(cameraKey => [
    cameraKey, timelineRangesBetween(indexedRanges.get(cameraKey), base, paddedEnd).map(({range, index, start, end}) => {
      const left = (Math.max(start, base) - base) / spanMs * 100;
      const width = (Math.min(end, paddedEnd) - Math.max(start, base)) / spanMs * 100;
      return <div key={index} className="chronologyTimelineRange"
        style={{ left: `${left}%`, width: `${Math.max(width, 0.35)}%` }}
        title={`${range.start_system ?? range.start} — ${range.end_system ?? range.end}`}
        onPointerDown={event => {
          pointerDownRef.current(event);
          const drag = dragStateRef.current;
          if (drag) {
            const clippedStart = Math.max(start, drag.startMs), clippedEnd = Math.min(end, drag.endMs);
            const rect = event.currentTarget.getBoundingClientRect();
            const leftPx = Math.max(rect.left, drag.rect.left);
            const rightPx = Math.min(rect.right, drag.rect.right);
            if (clippedEnd > clippedStart && rightPx > leftPx) {
              drag.rangeTargetMs = recordingRangeTarget(clippedStart, clippedEnd, (event.clientX - leftPx) / (rightPx - leftPx));
            }
          }
          event.stopPropagation();
        }}
      />;
    })
  ])), [cameraKeyList, indexedRanges, base, paddedEnd, spanMs]);

  // The membership of a sliding event window changes only at its edges;
  // moving within it does not regroup or rewrite every marker.
  const eventSlices = JSON.stringify(selectedCameraIds.map(String).map(camera => {
    const events = eventLanes.get(camera) || [];
    return [camera, timeBound(events, startMs, event => event.ms), timeBound(events, endMs, event => event.ms, true)];
  }));
  const eventGroupLayers = useMemo(() => new Map(JSON.parse(eventSlices).map(([key, first, last]) => [
    key, clusterTimelineEventSlice((eventLanes.get(key) || []).slice(first, last), spanMs, axisWidth)
  ])), [eventSlices, eventLanes, spanMs, axisWidth]);
  const pinnedEventId = eventPreview?.pinned ? eventPreview.id : null;
  const eventLayers = useMemo(() => new Map([...eventGroupLayers].map(([key, groups]) => [
    key, groups.map(group => {
      const event = group.events[0], clustered = group.events.length > 1;
      const label = clustered ? `${copy.cluster}: ${group.events.length}`
        : `${t(eventLabelKey(event))} · ${formatEventFeedTimestamp(event.ms, productTimezone, locale)}`;
      function preview(node, pinned) {
        const rect = node.getBoundingClientRect();
        setEventPreview({ id: event.id, events: group.events, pinned, x: rect.left + rect.width / 2,
          top: rect.top, bottom: rect.bottom });
      }
      return <button key={event.id} type="button" className={`cameraEventsTimelineMarker${clustered ? " isCluster" : ""}`}
        style={{ left: `${(group.ms - base) / spanMs * 100}%` }}
        aria-label={label} aria-expanded={clustered ? pinnedEventId === event.id : undefined}
        onPointerEnter={e => { if (!pinnedEventId && e.pointerType !== "touch") preview(e.currentTarget, false); }}
        onPointerLeave={() => setEventPreview(active => active?.pinned ? active : null)}
        onFocus={e => { if (!pinnedEventId) preview(e.currentTarget, false); }}
        onBlur={() => setEventPreview(active => active?.pinned ? active : null)}
        onPointerDown={e => e.stopPropagation()}
        onClick={e => {
          e.stopPropagation();
          if (clustered) preview(e.currentTarget, true);
          else { setEventPreview(null); selectTimeRef.current?.(new Date(event.ms)); }
        }}/>;
    })
  ])), [eventGroupLayers, base, spanMs, copy.cluster, t, locale, productTimezone, pinnedEventId]);

  function handlePointerDown(event) {
    if (event.button !== 0 || exportPreview) return;
    setEventPreview(null);

    if (event.target?.closest?.(".chronologyTimelineTrackLabel")) return;
    const rect = axisRef.current?.getBoundingClientRect();
    if (!rect || event.clientX < rect.left || event.clientX > rect.right) return;

    rootRef.current?.setPointerCapture?.(event.pointerId);
    dragStateRef.current = {
      pointerId: event.pointerId,
      startClientX: event.clientX,
      startClientY: event.clientY,
      startCenterMs: currentTs ? currentTs.getTime() : Date.now(),
      startMs,
      endMs,
      spanMs: endMs - startMs,
      rect,
      active: false,
    };
  }

  function handlePointerMove(event) {
    const state = dragStateRef.current;
    if (!state || state.pointerId !== event.pointerId) return;

    const deltaX = event.clientX - state.startClientX;
    if (!state.active && event.pointerType === "touch" && Math.abs(event.clientY - state.startClientY) > Math.max(DRAG_THRESHOLD_PX, Math.abs(deltaX))) {
      dragStateRef.current = null;
      rootRef.current?.releasePointerCapture?.(event.pointerId);
      return;
    }
    if (!state.active && Math.abs(deltaX) < DRAG_THRESHOLD_PX) {
      return;
    }

    if (!state.active) {
      state.active = true;
      setDragging(true);
      onDragStart?.();
    }

    if (!state.rect.width) return;

    event.preventDefault();
    const msPerPx = state.spanMs / state.rect.width;
    const nextMs = state.startCenterMs - deltaX * msPerPx;
    onPreviewTime?.(new Date(nextMs));
  }

  function finishPointerInteraction(event, cancelled = false) {
    const state = dragStateRef.current;
    if (!state || state.pointerId !== event.pointerId) return;

    dragStateRef.current = null;
    rootRef.current?.releasePointerCapture?.(event.pointerId);

    if (cancelled) {
      setDragging(false);
      if (state.active) onDragEnd?.(new Date(state.startCenterMs));
      return;
    }

    if (state.active) {
      const deltaX = event.clientX - state.startClientX;
      const msPerPx = state.spanMs / state.rect.width;
      const nextMs = state.startCenterMs - deltaX * msPerPx;
      setDragging(false);
      onDragEnd?.(new Date(nextMs));
      return;
    }

    setDragging(false);
    const clickX = Math.max(0, Math.min(state.rect.width, event.clientX - state.rect.left));
    const ratio = clickX / state.rect.width;
    const targetMs = state.startMs + (state.endMs - state.startMs) * ratio;
    onSelectTime?.(new Date(state.rangeTargetMs ?? targetMs));
  }

  function handleSeekKey(event) {
    if (!fullscreen || event.target !== event.currentTarget || !Number.isFinite(committedMs)) return;
    const step = event.key === "ArrowLeft" ? -10_000 : event.key === "ArrowRight" ? 10_000
      : event.key === "PageDown" ? -(endMs - startMs) / 10 : event.key === "PageUp" ? (endMs - startMs) / 10 : 0;
    if (!step) return;
    event.preventDefault();
    event.stopPropagation();
    onSelectTime?.(new Date(committedMs + step));
  }

  return (
    <div className={`chronologyTimelineCard ${compact ? "compact" : ""} ${fullscreen ? "fullscreenScrubber" : ""} ${isPreviewing ? "previewing" : ""}`}>
      <div className="chronologyTimelineFrame" data-scale={zoom.key} ref={frameRef}>
        <div className={`chronologyTimelineHeader${toolbar ? " hasToolbar" : ""}`}>
          {toolbar}
          <div className="chronologyTimelineContext">
            {!fullscreen && markerStatus && <button type="button" className="chronologyTimelineHeaderStatus markerNotice error"
              title={[markerStatus, archiveStatus].filter(Boolean).join(" · ")}
              aria-label={markerStatus} onClick={markersFailed ? retryMarkers : onZoomIn}>{markerStatus}</button>}
            {!fullscreen && !markerStatus && archiveStatus && <div className={`chronologyTimelineHeaderStatus${rangesError ? " error" : ""}`} role="status" title={archiveStatus} aria-label={archiveStatus}>
              <span className="chronologyTimelineHeaderStatusFull">{archiveStatus}</span>
              <span className="chronologyTimelineHeaderStatusShort" aria-hidden="true">{rangesError ? "Архив недоступен" : "Нет записей"}</span>
            </div>}
            <div className="chronologyTimelineZoomControls">
              <button
                type="button"
                className="chronologyTimelineZoomButton"
                onClick={onZoomOut}
                disabled={Boolean(exportPreview) || zoom.key === zoomKeys[0]}
                title="Уменьшить диапазон"
              >
                -
              </button>
              <div className="chronologyTimelineZoomLabel">{zoom.label}</div>
              <button
                type="button"
                className="chronologyTimelineZoomButton"
                onClick={onZoomIn}
                disabled={Boolean(exportPreview) || zoom.key === zoomKeys[zoomKeys.length - 1]}
                title="Увеличить диапазон"
              >
                +
              </button>
            </div>
          </div>
          <div className="chronologyTimelineHeaderCenter">
            <div className={`chronologyTimelineCenterLabel ${isPreviewing ? "preview" : ""}`}
              aria-description={isPreviewing && committedTimeLabel ? `Было: ${committedTimeLabel}` : undefined}>
              {toolbar ? <>
                <span>{currentClock ? compactChronologyDate(currentClock.date) : "—"}</span>
                <span>{currentClock?.time || "—"}</span>
              </> : <>
                <span className="chronologyTimelineStateText">{isPreviewing ? "Предпросмотр" : "Выбрано"}</span>
                <span>{currentTimeLabel || "—"}</span>
              </>}
            </div>
          </div>
        </div>

        <div
          ref={rootRef}
          className={`chronologyTimelineBody ${dragging ? "isDragging" : ""}`}
          style={{ "--chronology-pan": `${shiftPct}%` }}
          data-chronology-timeline-pointer="true"
          data-fullscreen-archive-scrubber={fullscreen ? "true" : undefined}
          tabIndex={fullscreen ? 0 : undefined}
          aria-label={fullscreen ? seekLabel : undefined}
          onKeyDown={handleSeekKey}
          aria-busy={rangesLoading}
          onPointerDown={handlePointerDown}
          onPointerMove={handlePointerMove}
          onPointerUp={(event) => finishPointerInteraction(event)}
          onPointerCancel={(event) => finishPointerInteraction(event, true)}
        >
          <div className="chronologyTimelineTimeLayer">
            <div className="chronologyTimelineAxis" ref={axisRef}>
              <div className="chronologyTimelinePan">{axisLayer}</div>
            </div>

            {exportBox && <div className="chronologyExportSelection" style={{ ...exportBox, height: `${exportHeight}px` }} />}
            {!exportPreview && <div className="chronologyTimelineCenterLine" />}
            {showCommittedMarker ? (
              <div className="chronologyTimelineCommittedMarker" style={{ left: `${committedLeftPct}%` }} title={`Выбрано: ${committedTimeLabel || "—"}`}>
                <div className="chronologyTimelineCommittedLine" />
              </div>
            ) : null}
          </div>

          {fullscreen && rangesError ? <div className="chronologyTimelineStatus error">{archiveStatus}</div> : null}

          {hasSelectedCameras ? (
            <div className={`chronologyTimelineTrackViewport${scrollTracks ? " isScrollLimited" : ""}`} ref={trackViewportRef}
              onScroll={event => { if (!exportTrackKey) normalTrackScroll.current = event.currentTarget.scrollTop;
                if (eventPreview) setEventPreview(null); }}>
              <div className="chronologyTimelineTracks" ref={tracksRef}>
              {trackOrder.map((cameraId) => {
                const cameraKey = String(cameraId);
                const cameraName = cameraNames?.[cameraKey] || `Камера ${cameraKey}`;

                return (
                  <div className="chronologyTimelineTrackRow" key={cameraKey} data-timeline-camera-id={cameraKey}
                    data-export-selected={pickedTracks.has(cameraKey) ? "true" : undefined}>
                    {!fullscreen && <div className="chronologyTimelineTrackLabel" title={cameraName}>{cameraName}</div>}

                    <div className="chronologyTimelineTrackLane">
                      {exportBox && pickedTracks.has(cameraKey) &&
                        <div className="chronologyExportCameraTint" data-camera-id={cameraKey} style={exportBox} />}
                      <div className="chronologyTimelinePan">{rangeLayers.get(cameraKey)}{eventLayers.get(cameraKey)}</div>
                      {!rangesLoading && !rangesError && !visibleCameras.has(cameraKey) ? (
                        <div className="chronologyTimelineTrackEmpty">нет архива</div>
                      ) : null}
                    </div>
                  </div>
                );
              })}
              </div>
            </div>
          ) : (
            <div className="chronologyTimelineEmpty">
              Выбери камеры для отображения диапазонов на таймлайне
            </div>
          )}
        </div>
      </div>
      {eventPreview && createPortal(<div className={`eventTimelinePreview${eventPreview.pinned ? " isPinned" : ""}`}
        data-event-marker-preview={eventPreview.id} role={eventPreview.pinned ? "group" : "tooltip"}
        aria-label={eventPreview.pinned ? copy.cluster : undefined}
        style={{
          left: Math.max(8, Math.min(eventPreview.x - 126, window.innerWidth - 260)),
          ...(eventPreview.top > 196 ? { bottom: window.innerHeight - eventPreview.top + 7 }
            : { top: eventPreview.bottom + 7 }),
        }} onPointerDown={e=>e.stopPropagation()} onClick={e=>e.stopPropagation()}
        onKeyDown={e=>{if(e.key==="Escape"){e.preventDefault();e.stopPropagation();setEventPreview(null);}}}>
        {eventPreview.pinned && <div className="eventTimelinePreviewHead"><strong>{copy.cluster}: {eventPreview.events.length}</strong>
          <EventFeedButton icon="close" label={copy.back} onClick={()=>setEventPreview(null)}/></div>}
        <div className="eventTimelinePreviewRows">
          {(eventPreview.pinned ? eventPreview.events : [eventPreview.events[0]]).map(event => <div className="eventTimelinePreviewItem" key={event.id}>
            <EventWorkspacePhoto event={event} label={copy.photo}/>
            <div><strong>{t(eventLabelKey(event))}</strong><time dateTime={event.timestamp_utc}>{formatEventFeedTimestamp(event.ms, productTimezone, locale)}</time></div>
            {eventPreview.pinned && <EventFeedButton icon="play" label={copy.go} onClick={()=>{
              setEventPreview(null); onSelectTime?.(new Date(event.ms));
            }}/>}
          </div>)}
        </div>
      </div>, document.fullscreenElement || document.body)}
    </div>
  );
}
