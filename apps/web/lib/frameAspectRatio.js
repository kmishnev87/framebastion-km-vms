// Measurements belong to one camera and stream. If they are absent or stale,
// use the saved dimensions for that stream, then the same 16:9 fallback.
const DEFAULT_RATIO = 16 / 9;
const finite = value => typeof value === "number" && Number.isFinite(value);

function frameRatio(size) {
  const width = Number(size?.width), height = Number(size?.height);
  const ratio = width / height;
  return finite(width) && finite(height) && width > 0 && height > 0 && finite(ratio) && ratio > 0 ? ratio : null;
}

export function savedFrameRatio(camera, stream = "main") {
  return frameRatio(camera?.stream_dimensions?.[stream]) ?? DEFAULT_RATIO;
}

export function effectiveFrameRatio(tile, camera, observed) {
  const measured = observed && observed.cameraId === String(tile.cameraId) && observed.stream === tile.stream
    ? frameRatio(observed) : null;
  return measured ?? savedFrameRatio(camera, tile.stream);
}
