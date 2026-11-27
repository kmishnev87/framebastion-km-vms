// Work against the unanimated row boxes, in scroll-content coordinates.
// Preview offsets never change those anchors or the saved camera order.
export function sidebarInsertionPlan(rows, sourceId, y, allowed, previous) {
  const from = rows.findIndex(row => row.id === sourceId);
  if (from < 0) return null;
  let first = from, last = from;
  while (first > 0 && allowed(rows[first - 1].id)) first--;
  while (last + 1 < rows.length && allowed(rows[last + 1].id)) last++;
  if (first > 0 && y < rows[first].top || last + 1 < rows.length && y > rows[last].bottom) return null;

  let to = from;
  for (let i = first; i < from; i++) {
    const mid = (rows[i].top + rows[i].bottom) / 2;
    if (y <= mid + (previous?.to <= i ? 3 : 0)) { to = i; break; }
  }
  for (let i = last; i > from; i--) {
    const mid = (rows[i].top + rows[i].bottom) / 2;
    if (y >= mid - (previous?.to >= i ? 3 : 0)) { to = i; break; }
  }
  if (to === from) return null;
  if (previous?.from === from && previous.to === to) return previous;

  const source = rows[from], up = to < from, offsets = Object.create(null);
  const gap = Math.max(0, up ? source.top - rows[from-1].bottom : rows[from+1].top - source.bottom);
  const shift = (source.bottom - source.top + gap) * (up ? 1 : -1);
  for (let i = up ? to : from + 1; i <= (up ? from - 1 : to); i++) offsets[rows[i].id] = shift;
  const original = rows.map(row => row.id), order = original.slice();
  order.splice(from, 1);
  order.splice(to, 0, sourceId);
  return { from, to, targetId: rows[to].id, position: up ? "before" : "after", offsets, original, order };
}

export function measureSidebarInsertion(row) {
  const list = row?.closest?.("[data-sidebar-camera-list]");
  const panel = list?.closest?.("[data-sidebar-camera-panel]");
  if (!panel) return null;
  const top = panel.getBoundingClientRect().top, scroll = panel.scrollTop;
  const rows = Array.from(list.querySelectorAll("[data-sidebar-camera-row]"), element => {
    const bounds = element.getBoundingClientRect();
    return { id: element.getAttribute("data-sidebar-camera-row"), top: bounds.top - top + scroll,
      bottom: bounds.bottom - top + scroll };
  });
  return { rows, list, panel };
}

export function sidebarPoint(surface, x, y) {
  if (!surface) return null;
  const box = surface.panel.getBoundingClientRect(), list = surface.list.getBoundingClientRect();
  const top = Math.max(box.top, list.top), bottom = Math.min(box.bottom, list.bottom);
  return x >= Math.max(box.left, list.left) && x <= Math.min(box.right, list.right) && y >= top && y <= bottom
    ? { y: y - box.top + surface.panel.scrollTop, top, bottom } : null;
}

export function isOnSidebarPanel(surface, x, y) {
  const box = surface?.panel.getBoundingClientRect();
  return Boolean(box && x >= box.left && x <= box.right && y >= box.top && y <= box.bottom);
}
