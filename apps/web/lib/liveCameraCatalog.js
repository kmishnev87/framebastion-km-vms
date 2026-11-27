export function mergeLiveCameraStatuses(cameras, statuses) {
  const statusById = new Map(statuses.map((row) => [String(row.id), row.status]));
  let changed = false;
  const next = cameras.map((camera) => {
    const key = String(camera.id);
    if (!statusById.has(key) || statusById.get(key) === camera.status) return camera;
    changed = true;
    return { ...camera, status: statusById.get(key) };
  });
  return changed ? next : cameras;
}
