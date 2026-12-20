"use client";
import { useEffect, useState } from "react";
import { apiFetch, captureAuthSession } from "./api";
import { CAMERA_EVENT_REFRESH } from "./cameraEvents";

export default function useTimelineCameraEvents(cameraIds, centerMs, hours) {
  const [events, setEvents] = useState([]);
  const [truncated, setTruncated] = useState(false);
  const [failed, setFailed] = useState(false);
  const [revision, setRevision] = useState(0);
  const key = cameraIds.map(String).sort().join(",");
  const hour = Number.isFinite(centerMs) ? Math.floor(centerMs / 3600000) : 0;
  useEffect(() => {
    let pending = null;
    const refresh = event => {
      if (event.detail?.markersChanged === false || pending != null) return;
      pending = setTimeout(() => { pending = null; setRevision(value => value + 1); }, 250);
    };
    window.addEventListener(CAMERA_EVENT_REFRESH, refresh);
    return () => { clearTimeout(pending); window.removeEventListener(CAMERA_EVENT_REFRESH, refresh); };
  }, []);
  useEffect(() => {
    setFailed(false); setTruncated(false);
    if (!key) { setEvents([]); setTruncated(false); return undefined; }
    const controller = new AbortController();
    const current = captureAuthSession();
    const half = Number(hours) * 1800000 + 3600000;
    // Keep the UTC offset; the one-hour margin avoids refetching on every
    // playback clock tick.
    const from = new Date(hour * 3600000 - half).toISOString();
    const to = new Date(hour * 3600000 + half).toISOString();
    const params = new URLSearchParams({ camera_ids: key, from, to });
    setEvents([]);
    apiFetch(`/camera-events/markers?${params}`, { signal: controller.signal }).then(value => {
      if (!controller.signal.aborted && current()) { setEvents(value.items || []); setTruncated(Boolean(value.truncated)); }
    }).catch(() => { if (!controller.signal.aborted && current()) { setEvents([]); setTruncated(false); setFailed(true); } });
    return () => controller.abort();
  }, [key, hour, hours, revision]);
  return { events, truncated, failed, retry: () => setRevision(n => n + 1) };
}
