"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import CompactVideoCanvas from "./CompactVideoCanvas";
import { createAreaVideoRenderer } from "../lib/videoAreaGpu";

const COOL_MS = 150;

function AreaVideoCanvas({ videoRef, active, generation, plan: nextPlan, holdRef, holding, className, onFrameState }) {
  const ref = useRef(null);
  const settings = useRef(null);
  settings.current = nextPlan;
  const queueRef = useRef(null);
  useEffect(() => {
    const canvas = ref.current;
    const video = videoRef.current;
    if (!active || !canvas || !video) return undefined;

    const win = canvas.ownerDocument.defaultView;
    let gpu = null, plan = null;
    let pending = 0, frameId = 0, frameRaf = 0, cool = 0;
    let closed = false, failed = false, lastState = "", lastPlan = "";
    let samples = 0, slow = 0, skipped = 0, lastPresented = 0, lastTotal = -1;

    function publish(ready, reason, error = "") {
      if (closed) return;
      const ratio = plan ? 1 / plan.factor : null;
      const facts = `${ready}:${reason}:${error}:${ratio}`;
      if (facts === lastState) return;
      lastState = facts;
      canvas.dataset.compactCanvasReady = String(ready);
      onFrameState({ ready, reason, error, generation, ratio,
        mode: ready ? "area" : "normal", qualityTier: ready ? "area" : "normal" });
    }

    function fail(reason) {
      if (failed || closed) return;
      failed = true;
      publish(false, "area-fallback", reason);
      stopFrames();
    }

    function stopFrames() {
      if (frameId) video.cancelVideoFrameCallback?.(frameId);
      if (frameRaf) win.cancelAnimationFrame(frameRaf);
      frameId = frameRaf = 0;
      samples = slow = skipped = lastPresented = 0;
    }

    function scheduleFrame() {
      if (closed || failed || holdRef?.current || !plan?.filter || frameId || frameRaf || video.paused || video.ended || video.seeking) return;
      if (typeof video.requestVideoFrameCallback === "function") {
        frameId = video.requestVideoFrameCallback((_, metadata) => {
          frameId = 0;
          if (!closed && !failed && plan?.filter && !video.seeking) draw(metadata);
          scheduleFrame();
        });
      } else {
        frameRaf = win.requestAnimationFrame(() => {
          frameRaf = 0;
          const total = video.getVideoPlaybackQuality?.()?.totalVideoFrames;
          if (total == null || total !== lastTotal) { lastTotal = total; draw(); }
          scheduleFrame();
        });
      }
    }

    const canDraw = () => !holdRef?.current && plan && video.readyState >= 2 && !video.seeking
      && video.videoWidth === plan.source.width && video.videoHeight === plan.source.height;

    function draw(metadata) {
      if (closed || failed || !plan?.filter || !canDraw()) return;
      // Non-square coded samples can have different texture dimensions from
      // the display image. Keep the proven renderer for those sources.
      if (metadata?.width && metadata?.height &&
          (metadata.width !== plan.source.width || metadata.height !== plan.source.height)) {
        fail("area-source-geometry");
        return;
      }
      try {
        const start = win.performance.now();
        gpu.draw(video, plan);
        if (metadata) {
          samples++;
          if (win.performance.now() - start > 8) slow++;
          if (Number.isFinite(metadata.presentedFrames)) {
            if (lastPresented) skipped += Math.max(0, metadata.presentedFrames - lastPresented - 1);
            lastPresented = metadata.presentedFrames;
          }
          if (samples >= 30) {
            // One-way fallback for this source. No quality oscillation when
            // several tiles compete for resources or the client is slow.
            if (slow >= 10 || skipped >= 8) { fail("area-frame-budget"); return; }
            samples = slow = skipped = 0;
          }
        }
        publish(true, "drawn");
      } catch (error) {
        fail(error?.message?.startsWith("area-") ? error.message : "area-draw");
      }
    }

    function applyPlan() {
      pending = 0;
      if (closed || failed) return;
      // No usable frame yet (or the archive is reopening at its target time):
      // leave both the compositor's pixels and the published renderer intact.
      if (holdRef?.current) { stopFrames(); return; }
      plan = settings.current;
      if (!plan) return;
      const { box } = plan;
      const signature = `${plan.source.width}x${plan.source.height}:${box.width}x${box.height}`;
      if (signature !== lastPlan) {
        lastPlan = signature;
        canvas.dataset.areaPhysicalSize = `${box.width}x${box.height}`;
        canvas.dataset.areaTargetSize = `${plan.target.width}x${plan.target.height}`;
        canvas.dataset.areaFootprint = `${plan.footprintX.toFixed(4)}x${plan.footprintY.toFixed(4)}`;
      }
      if (!plan?.warm) {
        stopFrames();
        if (canDraw()) publish(false, "native-size");
        if (gpu && !cool) cool = win.setTimeout(() => {
          cool = 0;
          if (gpu && !plan?.warm) { gpu.dispose(); gpu = null; }
        }, COOL_MS);
        return;
      }
      if (cool) { win.clearTimeout(cool); cool = 0; }
      if (!canDraw()) return;
      if (!plan.supported) { fail("area-ratio-limit"); return; }
      try {
        if (!gpu) gpu = createAreaVideoRenderer(canvas);
      } catch (error) {
        fail(error?.message?.startsWith("area-") ? error.message : "area-gpu-unavailable");
        return;
      }
      if (!plan.filter) {
        stopFrames();
        publish(false, "native-size");
        return;
      }
      // Static changes also paint when paused: no play() or seek is needed.
      draw();
      scheduleFrame();
    }

    function queue() {
      if (!closed && !failed && !pending) pending = win.requestAnimationFrame(applyPlan);
    }

    const events = ["loadedmetadata", "loadeddata", "canplay", "resize", "play", "playing", "pause", "seeked"];
    const contextLost = () => fail("area-context-lost");
    canvas.addEventListener("webglcontextlost", contextLost);
    events.forEach((name) => video.addEventListener(name, queue));
    queueRef.current = queue;
    queue();

    return () => {
      closed = true;
      stopFrames();
      if (pending) win.cancelAnimationFrame(pending);
      if (cool) win.clearTimeout(cool);
      queueRef.current = null;
      events.forEach((name) => video.removeEventListener(name, queue));
      canvas.removeEventListener("webglcontextlost", contextLost);
      gpu?.dispose();
      onFrameState({ ready: false, generation, reason: "inactive", error: "" });
    };
  }, [active, generation, onFrameState, videoRef, holdRef]);
  useEffect(() => { queueRef.current?.(); }, [nextPlan, holding]);

  return active ? <canvas ref={ref} className={className} data-area-video="" aria-hidden="true"/> : null;
}

export default function AdaptiveVideoCanvas({ videoRef, active, generation, plan, placement, holdRef, holding, legacy, className, onFrameState }) {
  const [failed, setFailed] = useState(null);
  const areaState = useCallback((state) => {
    if (state.reason === "area-fallback") setFailed({ generation: state.generation, error: state.error });
    onFrameState(state);
  }, [onFrameState]);
  const fallback = failed && failed.generation === generation ? failed : null;
  if (fallback) return <CompactVideoCanvas key={generation} videoRef={videoRef} generation={generation}
    active={active} legacy={legacy} plan={plan} placement={placement} holdRef={holdRef} holding={holding}
    className={className} onFrameState={onFrameState} />;
  return <AreaVideoCanvas key={generation} videoRef={videoRef} active={active} generation={generation}
    plan={plan} holdRef={holdRef} holding={holding} className={className} onFrameState={areaState} />;
}
