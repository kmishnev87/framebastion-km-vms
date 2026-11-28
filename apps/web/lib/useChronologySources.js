"use client";

import { useEffect, useRef, useState } from "react";
import { apiFetch } from "./api";
import { createCoalescedPlaybackResolver } from "./coalescedPlaybackResolver";
import { reconcilePlaybackMembership } from "./workspaceContinuity";
import { archiveSourceCovers } from "./archiveGroupPlayback";
import { archiveLookupBackoff, ARCHIVE_LOOKAHEAD_MS, knownArchiveGap } from "./archiveRangeCoverage";

async function boundedLookup(url, signal, options = {}) {
  const controller = new AbortController();
  const abort = () => controller.abort();
  if (signal?.aborted) abort();
  else signal?.addEventListener("abort", abort, { once: true });
  const timer = setTimeout(abort, 12000);
  try { return await apiFetch(url, { ...options, signal: controller.signal }); }
  finally { clearTimeout(timer); signal?.removeEventListener("abort", abort); }
}

function sourceDuration(response) {
  if (Number(response?.duration_sec) > 0) return Number(response.duration_sec);
  const utc = value => Date.parse(/(?:Z|[+-]\d\d:\d\d)$/.test(value || "") ? value : `${value}Z`);
  return Math.max(0, (utc(response?.file_end) - utc(response?.file_start)) / 1000) || 0;
}

function eventReferenceForTile(event, tile) {
  return event?.cameraId === String(tile.cameraId) && (!event.tileId || event.tileId === tile.id) ? event.playbackRef : null;
}

function playbackForCamera(tile, ts, signal, preferredRef) {
  const reference = preferredRef ? `&playback_ref=${encodeURIComponent(preferredRef)}` : "";
  return boundedLookup(
    `/chronology/playback?camera_id=${encodeURIComponent(tile.cameraId)}&ts=${encodeURIComponent(ts)}${reference}`, signal);
}

export default function useChronologySources({ tilesRef, tileSourceKey, currentTs, currentTsRef, isPlaying, isScrubbingRef,
  formatProductTimestampParam, rangeCoverageRef, getEventPlaybackAt, captureWorkspaceLookup }) {
  const playbackMapRef = useRef({});
  const [playbackMap, setPlaybackMap] = useState({});
  const playbackResolverRef = useRef(null);
  const membershipResolverRef = useRef(null);
  const warmedSources = useRef(new Map());
  const batchingUnavailable = useRef(false);
  if (!playbackResolverRef.current) {
    const playback = createCoalescedPlaybackResolver();
    const membership = createCoalescedPlaybackResolver();
    membershipResolverRef.current = membership;
    playbackResolverRef.current = { resolve: playback.resolve, invalidate() {
      playback.invalidate();
      membership.invalidate();
    } };
  }

  function applySources(results, { onlyMissing = false } = {}) {
    const previous = playbackMapRef.current;
    const incoming = new Map(results);
    const next = {};
    for (const tile of tilesRef.current) {
      const matches = source => source && String(source.sourceCameraId ?? source.cameraId ?? "") === String(tile.cameraId);
      const old = previous[tile.id], fresh = incoming.get(tile.id);
      if (onlyMissing && matches(old)) next[tile.id] = old;
      else if (matches(fresh)) next[tile.id] = fresh;
      else if (matches(old)) next[tile.id] = old;
    }
    if (Object.keys(next).length === Object.keys(previous).length
      && Object.keys(next).every(id => next[id] === previous[id])) return;
    playbackMapRef.current = next;
    setPlaybackMap(next);
  }

  function discardWarmedSources() {
    for (const value of warmedSources.current.values()) value.controller.abort();
    warmedSources.current.clear();
  }

  function resolveTiles(tiles, ts, signal, resolve, isCurrent) {
    const pending = [];
    const lookup = (tile, reference) => new Promise((ok, fail) => pending.push({ tile, reference, ok, fail }));
    // A cache hit/gap does not enqueue a request. All actual synchronous
    // lookups for this instant register before their first await.
    const results = tiles.map(tile => resolve(tile, lookup));
    const singles = () => {
      for (const item of pending) {
        playbackForCamera(item.tile, ts, signal, item.reference).then(item.ok, item.fail);
      }
    };
    if (pending.length < 2 || pending.length > 16 || batchingUnavailable.current) singles();
    else {
      const started = Date.now();
      const items = pending.map(({ tile, reference }) => ({
        camera_id: Number(tile.cameraId), ...(reference ? { playback_ref: reference } : {}),
      }));
      boundedLookup("/chronology/playback/batch", signal, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ts, items }),
      }).then(data => {
        if (!Array.isArray(data?.items) || data.items.length !== pending.length
          || data.items.some((item, index) => String(item?.camera_id) !== String(pending[index].tile.cameraId))) {
          throw new Error("Invalid chronology batch response");
        }
        data.items.forEach((item, index) => pending[index].ok({ ...item, batchRequestedAt: started }));
      }).catch(error => {
        if (!signal?.aborted && (isCurrent?.() ?? true) && [404, 405, 501].includes(error?.status)) {
          // The previous server binary can still serve individual lookups.
          batchingUnavailable.current = true;
          singles();
        } else for (const item of pending) item.fail(error);
      });
    }
    return Promise.all(results);
  }

  async function fetchPlaybackForTile(tile, ts, forceReload = false, targetMs = currentTs?.getTime(), signal, automatic = false,
    preferredRef = null, lookup = null) {
    const prev = playbackMapRef.current[tile.id];
    const sameCamera = String(prev?.sourceCameraId || prev?.cameraId || "") === String(tile.cameraId || "");
    if (!forceReload && sameCamera && (!preferredRef || (automatic && prev?.playbackRef === preferredRef))
      && archiveSourceCovers(prev, targetMs)) {
      return automatic ? prev : { ...prev, offsetSec: Math.max(0, (targetMs - prev.sourceStartMs) / 1000) };
    }
    if (!preferredRef && !forceReload && automatic && sameCamera && prev?.lookupState === "error"
      && Date.now() < prev.retryAfterMs) return prev;
    if (!preferredRef && !forceReload && automatic && rangeCoverageRef?.current && Number.isFinite(targetMs)) {
      const gap = knownArchiveGap(rangeCoverageRef.current, tile.cameraId, targetMs);
      const cameraId = String(tile.cameraId || "");
      const warmed = warmedSources.current.get(tile.id);
      if (gap) {
        if (gap.next != null && gap.next - targetMs <= ARCHIVE_LOOKAHEAD_MS
            && (warmed?.cameraId !== cameraId || warmed?.start !== gap.next || Date.now() > warmed.expires)) {
          warmed?.controller.abort();
          const controller = new AbortController();
          const task = { cameraId, start: gap.next, expires: Date.now() + 12000, controller };
          warmedSources.current.set(tile.id, task);
          fetchPlaybackForTile(tile, formatProductTimestampParam(new Date(gap.next)), true, gap.next, controller.signal)
            .then(value => { if (archiveSourceCovers(value, gap.next)) task.source = value; }).catch(() => {});
        }
        if (sameCamera && prev?.lookupState === "empty") return prev;
        return { hasVideo: false, lookupState: "empty", availabilityStatus: "no_recording", cameraId,
          relPath: null, offsetSec: 0, playbackKey: `${tile.id}-known-gap-${Date.now()}` };
      }
      if (warmed?.cameraId === cameraId && Date.now() <= warmed.expires && archiveSourceCovers(warmed.source, targetMs)) {
        warmedSources.current.delete(tile.id);
        return { ...warmed.source, offsetSec: Math.max(0, (targetMs - warmed.source.sourceStartMs) / 1000) };
      }
    }
    if (!preferredRef && !forceReload && automatic && sameCamera && prev?.lookupState === "empty"
      && Date.now() < prev.retryAfterMs && targetMs >= prev.requestedMs && targetMs < prev.requestedMs + 3000) return prev;

    if (!tile.cameraId) {
      return {
        hasVideo: false,
        lookupState: "empty",
        cameraId: null,
        relPath: null,
        offsetSec: 0,
        playbackKey: forceReload || !prev ? `${tile.id}-empty-${Date.now()}` : prev.playbackKey,
      };
    }

    try {
      const response = await (lookup ? lookup(tile, preferredRef) : playbackForCamera(tile, ts, signal, preferredRef));

      const hasVideo = Boolean(response?.has_video);
      const relPath = hasVideo ? (response?.rel_path || null) : null;
      const segmentId = response?.segment_id || null;
      const archiveRootId = response?.archive_root_id || null;
      const playbackRef = response?.playback_ref || null;
      const availabilityStatus = String(response?.availability_status || (hasVideo ? "available" : "no_recording"));
      const offsetSec = hasVideo ? Number(response?.offset_sec || 0) : 0;
      const cameraId = String(tile.cameraId);
      const containerFormat = hasVideo ? String(response?.container_format || "").toLowerCase() : "";
      const fileExtension = hasVideo ? String(response?.file_extension || "").toLowerCase() : "";
      const mimeType = hasVideo ? String(response?.mime_type || "").toLowerCase() : "";
      const lookupState = hasVideo ? "available" : availabilityStatus === "no_recording" ? "empty" : "error";
      const sourceStartMs = hasVideo && Number.isFinite(targetMs) ? targetMs - offsetSec * 1000 : null;
      const durationSec = hasVideo ? sourceDuration(response) : 0;
      const expiresIn = Math.min(600, Number(response?.expires_in || 0));
      const batchGrant = hasVideo && typeof response?.media_token === "string" && response.media_token.length > 0
        && expiresIn > 0 && Number.isFinite(response.batchRequestedAt)
        ? { token: response.media_token, expiresAt: response.batchRequestedAt + 1000 * expiresIn } : null;

      const sameSource =
        !forceReload &&
        prev &&
        Boolean(prev.hasVideo) === hasVideo &&
        String(prev.cameraId || "") === String(cameraId || "") &&
        String(prev.relPath || "") === String(relPath || "") &&
        String(prev.segmentId || "") === String(segmentId || "") &&
        String(prev.archiveRootId || "") === String(archiveRootId || "");

      return {
        hasVideo,
        lookupState,
        sourceStartMs,
        sourceEndMs: Number.isFinite(sourceStartMs) && durationSec > 0 ? sourceStartMs + durationSec * 1000 : null,
        durationSec,
        requestedMs: targetMs,
        ...(lookupState === "error" ? archiveLookupBackoff(sameCamera ? prev : null) : { retryAfterMs: Date.now() + 3000 }),
        cameraId,
        relPath,
        segmentId,
        archiveRootId,
        playbackRef,
        availabilityStatus,
        offsetSec,
        containerFormat,
        fileExtension,
        mimeType,
        batchGrant,
        playbackKey: sameSource
          ? prev.playbackKey
          : `${tile.id}-${cameraId || "empty"}-${segmentId || relPath || "empty"}-${archiveRootId || "root"}-${availabilityStatus}-${offsetSec}-${containerFormat || fileExtension || "unknown"}-${Date.now()}`,
      };
    } catch (error) {
      if (signal?.aborted) throw error;
      if (!preferredRef && sameCamera && archiveSourceCovers(prev, targetMs)) return prev;
      return {
        hasVideo: false,
        lookupState: "error",
        ...(sameCamera && prev ? archiveLookupBackoff(prev) : archiveLookupBackoff(null)),
        availabilityStatus: "lookup_error",
        cameraId: String(tile.cameraId),
        relPath: null,
        offsetSec: 0,
        playbackKey: `${tile.id}-error-${Date.now()}`,
      };
    }
  }

  async function resolvePlaybackForTimestamp(ts, forceReload = false, automatic = false, targetMs = currentTs?.getTime(),
    eventSource = getEventPlaybackAt?.(targetMs)) {
    if (!automatic) {
      membershipResolverRef.current.invalidate();
      discardWarmedSources();
    }
    const sourceTiles = tilesRef.current;
    const isCurrent = captureWorkspaceLookup?.();
    return playbackResolverRef.current.resolve({
      automatic,
      valid: () => (isCurrent?.() ?? true) &&
        (!eventSource?.tileId || !getEventPlaybackAt || getEventPlaybackAt(targetMs) === eventSource),
      run: signal => resolveTiles(sourceTiles, ts, signal, async (tile, lookup) => {
        const reference = eventReferenceForTile(eventSource, tile);
        const value = await fetchPlaybackForTile(tile, ts, forceReload, targetMs, signal, automatic, reference, lookup);
        return [tile.id, value === playbackMapRef.current[tile.id] ? value : { ...value, sourceCameraId: String(tile.cameraId) }];
      }, isCurrent),
      apply: applySources,
    });
  }

  useEffect(() => {
    // Membership is not a seek. Keep every unchanged player's source/key and
    // current position; only resolve newly added or reassigned tiles.
    membershipResolverRef.current.invalidate();
    discardWarmedSources();
    if (!tilesRef.current.length) playbackResolverRef.current.invalidate();
    const { missing } = reconcilePlaybackMembership(tilesRef.current, playbackMapRef.current);
    applySources([]);
    if (!currentTs || !missing.length) return;
    const targetMs = currentTs.getTime();
    const event = getEventPlaybackAt?.(targetMs);
    const isCurrent = captureWorkspaceLookup?.();
    membershipResolverRef.current.resolve({
      valid: () => (isCurrent?.() ?? true) && (!currentTsRef || currentTsRef.current?.getTime() === targetMs),
      run: signal => {
        const ts = formatProductTimestampParam(currentTs);
        return resolveTiles(missing, ts, signal, async (tile, lookup) => [tile.id, {
          ...await fetchPlaybackForTile(tile, ts, false, targetMs, signal, false, eventReferenceForTile(event, tile), lookup),
          sourceCameraId: String(tile.cameraId),
        }], isCurrent);
      },
      apply: results => applySources(results, { onlyMissing: true }),
    });
  }, [tileSourceKey]);

  useEffect(() => {
    if (!isPlaying || !currentTs || isScrubbingRef.current) return;
    resolvePlaybackForTimestamp(formatProductTimestampParam(currentTs), false, true, currentTs.getTime());
  }, [currentTs, isPlaying]);

  useEffect(() => () => { discardWarmedSources(); playbackResolverRef.current.invalidate(); }, []);
  return { playbackMap, playbackMapRef, playbackResolverRef, resolvePlaybackForTimestamp };
}
