export const VIDEO_SCALE_PREPARE = 1.2;
export const VIDEO_SCALE_START = 1.25;
export const VIDEO_SCALE_FULL_AREA = 2;
export const VIDEO_SCALE_MAX_TAPS = 128;

const dim = (value) => Number.isFinite(value) ? Math.max(0, Math.round(value)) : 0;

export function videoSampleFootprint(factor) {
  if (factor <= VIDEO_SCALE_START) return 1;
  if (factor >= VIDEO_SCALE_FULL_AREA) return factor;
  const t = (factor - VIDEO_SCALE_START) / (VIDEO_SCALE_FULL_AREA - VIDEO_SCALE_START);
  return 1 + (factor - 1) * t * t * (3 - 2 * t);
}

export function planPhysicalVideoScale(sourceWidth, sourceHeight, deviceWidth, deviceHeight) {
  const source = { width: dim(sourceWidth), height: dim(sourceHeight) };
  const box = { width: dim(deviceWidth), height: dim(deviceHeight) };
  if (!source.width || !source.height || !box.width || !box.height) return null;
  const contain = Math.min(box.width / source.width, box.height / source.height);
  const width = Math.max(1, Math.round(source.width * contain));
  const height = Math.max(1, Math.round(source.height * contain));
  const x = (box.width - width) / 2;
  const y = (box.height - height) / 2;
  const shrinkX = source.width / width;
  const shrinkY = source.height / height;
  const factor = Math.max(shrinkX, shrinkY);
  const footprintX = videoSampleFootprint(shrinkX);
  const footprintY = videoSampleFootprint(shrinkY);
  return {
    source, box, target: { width, height, x, y }, factor, footprintX, footprintY,
    warm: factor >= VIDEO_SCALE_PREPARE,
    filter: factor > VIDEO_SCALE_START,
    // Two samples of headroom cover the two fractional ends of the kernel.
    supported: Math.max(footprintX, footprintY) <= VIDEO_SCALE_MAX_TAPS - 2,
  };
}

export function snapVideoTarget(plan) {
  return { ...plan.target, x: Math.floor(plan.target.x), y: Math.floor(plan.target.y) };
}

// Percentages use the same pixel grid as the outer canvas. They keep the
// picture and any overlay on the same edges even when CSS/DPR are fractional.
export function videoFramePlacement(plan) {
  if (!plan) return undefined;
  const { x, y, width, height } = snapVideoTarget(plan);
  const percent = (value, size) => `${100 * value / size}%`;
  return {
    left: percent(x, plan.box.width),
    top: percent(y, plan.box.height),
    width: percent(width, plan.box.width),
    height: percent(height, plan.box.height),
  };
}

export function physicalVideoBox(element, entry) {
  const rect = entry?.contentRect || element.getBoundingClientRect();
  const ratio = element.ownerDocument?.defaultView?.devicePixelRatio || 1;
  const scaled = { width: dim(rect.width * ratio), height: dim(rect.height * ratio) };
  const physical = entry?.devicePixelContentBoxSize?.[0] || entry?.devicePixelContentBoxSize;
  // Respect the observer's pixel snapping, but reject a stale/unscaled box
  // (observed in Edge with emulated DPR). A one-pixel discrepancy is rounding.
  if (physical?.inlineSize && physical?.blockSize &&
      Math.abs(physical.inlineSize - scaled.width) <= 1 &&
      Math.abs(physical.blockSize - scaled.height) <= 1) {
    return { width: physical.inlineSize, height: physical.blockSize };
  }
  return scaled;
}
