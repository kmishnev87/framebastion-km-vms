import { clipOwnerId } from "./currentUser";
export const activityKey = "kmvms-clips-awaiting-v2:";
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

const memory = new Map();
export function clipNotices(owner = clipOwnerId()) {
  if (!owner) return [];
  let data;
  try { data = JSON.parse(localStorage.getItem(activityKey + owner) || "{}"); }
  catch { data = memory.get(owner); }
  return Object.entries(data || {}).filter(([id, value]) =>
    /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(id) && Number.isFinite(value?.since)
    && value.since <= Date.now() && Date.now() - value.since < 7 * 86400000)
    .sort((a,b) => b[1].since - a[1].since).slice(0,32)
    .map(([id, value]) => ({id, since:value.since, ready:value.ready === true, is_package:value.is_package === true}));
}

export function pendingClipNotices(owner) {
  return clipNotices(owner).filter(row => !row.ready).map(row => row.id);
}

export function changeClipNotice(id, track = true, ready = null) {
  const owner = clipOwnerId();
  if (!owner || !id) return;
  const stored = Object.fromEntries(clipNotices(owner).map(row => [row.id, row]));
  if (track) stored[id] = { since: ready ? stored[id]?.since ?? Date.now() : Date.now(),
    ready: Boolean(ready), is_package: Boolean(ready?.is_package) };
  else delete stored[id];
  memory.set(owner, stored);
  try { localStorage.setItem(activityKey + owner, JSON.stringify(stored)); } catch {}
  window.dispatchEvent(new Event(activityChanged));
}
