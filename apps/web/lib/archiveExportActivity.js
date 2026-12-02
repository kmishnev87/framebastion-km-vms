export const activityKey = "kmvms-clips-awaiting-v1";
export const activityChanged = "kmvms-clips-activity";
export const activitySnapshot = "kmvms-clips-activity-snapshot";
export const archiveClipOpen = "kmvms-open-ready-clip";
export const activeClipStatuses = new Set(["queued", "running", "cancelling"]);

export function archiveRequestId() {
  const bytes = globalThis.crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  const hex = Array.from(bytes, n => n.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

let memory = {};
export function pendingClipNotices() {
  try {
    const stored = JSON.parse(localStorage.getItem(activityKey) || "{}");
    return Object.entries(stored).filter(([id, since]) => /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(id) && Date.now() - since < 7 * 86400000)
      .sort((a, b) => b[1] - a[1]).slice(0, 32).map(([id]) => id);
  } catch (_) { return Object.keys(memory); }
}

export function changeClipNotice(id, track = true) {
  if (!id) return;
  const ids = pendingClipNotices();
  let latest;
  try { latest = JSON.parse(localStorage.getItem(activityKey) || "{}"); }
  catch (_) { latest = memory; }
  const stored = Object.fromEntries(ids.map(key => [key, latest[key]]));
  if (track) stored[id] = Date.now(); else delete stored[id];
  memory = stored;
  try { localStorage.setItem(activityKey, JSON.stringify(stored)); } catch (_) { /* Private storage can be disabled. */ }
  window.dispatchEvent(new Event(activityChanged));
}
