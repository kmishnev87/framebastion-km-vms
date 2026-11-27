export const MIGRATION_REVISION_EVENT = "kmvms:archive-migration-revision";
export const ACTIVE_INTERVAL_MS = 4000;
export const IDLE_INTERVAL_MS = 60000;
let revision = { session: "", version: "" };

export function migrationRevisionFor(session) {
  return session && revision.session === session ? revision.version : "";
}

export function acceptMigrationRevision(session, version, win = window) {
  if (!session || typeof version !== "string" || !/^[0-9a-f]{32}$/.test(version)) return;
  if (revision.session === session && revision.version === version) return;
  revision = { session, version };
  win.dispatchEvent(new Event(MIGRATION_REVISION_EVENT));
}

export function watchMigrationActivity({ win, doc, read, update, current }) {
  const controller = new AbortController();
  let pending = false, rerun = false, timer, active = false;
  const available = () => !controller.signal.aborted && current() && doc.visibilityState === "visible";
  async function refresh() {
    win.clearTimeout(timer);
    if (!available()) return;
    if (pending) { rerun = true; return; }
    pending = true;
    try {
      const value = await read(controller.signal);
      if (available()) {
        active = Boolean(value);
        update(value);
      }
    } catch (error) {
      // A temporary network error doesn't say a known active transfer ended.
      if (available() && [401, 403].includes(error?.status)) {
        active = false;
        update(null);
      }
    } finally {
      pending = false;
      if (available()) {
        if (rerun) { rerun = false; void refresh(); }
        else timer = win.setTimeout(refresh, active ? ACTIVE_INTERVAL_MS : IDLE_INTERVAL_MS);
      } else rerun = false;
    }
  }
  win.addEventListener(MIGRATION_REVISION_EVENT, refresh);
  win.addEventListener("focus", refresh);
  doc.addEventListener("visibilitychange", refresh);
  void refresh();
  return () => {
    controller.abort();
    win.clearTimeout(timer);
    win.removeEventListener(MIGRATION_REVISION_EVENT, refresh);
    win.removeEventListener("focus", refresh);
    doc.removeEventListener("visibilitychange", refresh);
  };
}
