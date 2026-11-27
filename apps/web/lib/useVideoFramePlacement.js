import { useEffect, useMemo, useState } from "react";
import { physicalVideoBox, planPhysicalVideoScale, videoFramePlacement } from "./videoAreaScale";

const EMPTY_BOX = { width: 0, height: 0, physicalWidth: 0, physicalHeight: 0 };

export default function useVideoFramePlacement(elementRef, source) {
  const [box, setBox] = useState(EMPTY_BOX);
  useEffect(() => {
    const element = elementRef.current, win = element?.ownerDocument.defaultView;
    if (!win) return undefined;
    let query, observer;
    const measure = (entry) => {
      const rect = entry?.contentRect || element.getBoundingClientRect();
      const physical = physicalVideoBox(element, entry);
      const next = { width: Math.round(rect.width), height: Math.round(rect.height),
        physicalWidth: physical.width, physicalHeight: physical.height };
      setBox(prev => prev.width === next.width && prev.height === next.height
        && prev.physicalWidth === next.physicalWidth && prev.physicalHeight === next.physicalHeight ? prev : next);
    };
    const resize = () => measure();
    const watchDpr = () => {
      query?.removeEventListener?.("change", watchDpr);
      query = win.matchMedia?.(`(resolution: ${win.devicePixelRatio || 1}dppx)`);
      query?.addEventListener?.("change", watchDpr);
      measure();
    };
    if (win.ResizeObserver) {
      observer = new win.ResizeObserver(([entry]) => { if (entry) measure(entry); });
      try { observer.observe(element, { box: "device-pixel-content-box" }); }
      catch (_) { observer.observe(element); }
    }
    win.addEventListener("resize", resize);
    watchDpr();
    return () => {
      observer?.disconnect();
      win.removeEventListener("resize", resize);
      query?.removeEventListener?.("change", watchDpr);
    };
  }, [elementRef]);

  const width = source?.width, height = source?.height;
  const plan = useMemo(() => planPhysicalVideoScale(width, height, box.physicalWidth, box.physicalHeight),
    [width, height, box.physicalWidth, box.physicalHeight]);
  const placement = useMemo(() => videoFramePlacement(plan), [plan]);
  return { rect: box, plan, placement };
}
