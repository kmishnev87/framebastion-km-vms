export function selectedArchiveCameraIds(cameras, requested) {
  const wanted = new Set(requested.map(String));
  return Array.from(new Set(cameras.map(camera => String(camera.id)))).filter(id => wanted.has(id));
}

export function promoteExportTracks(ids, selected) {
  if (!selected?.length) return ids;
  const picked = new Set(selected.map(String));
  const first = [], rest = [];
  for (const id of ids) (picked.has(String(id)) ? first : rest).push(id);
  return first.concat(rest);
}
