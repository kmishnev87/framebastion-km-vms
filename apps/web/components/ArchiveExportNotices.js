"use client";

import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { apiFetch, captureAuthSession } from "../lib/api";
import { useCurrentUser, clipOwnerId } from "../lib/currentUser";
import { useAuthSession } from "../lib/useAuthSession";
import { useLocaleText } from "../lib/i18n";
import { activeClipStatuses, activityChanged, activityKey, activitySnapshot, archiveClipOpen, changeClipNotice, clipNotices, pendingClipNotices } from "../lib/archiveExportActivity";
import useArchiveExport from "../lib/useArchiveExport";
import ArchiveExportDialog, { ArchiveClipCloseButton } from "./ArchiveExportDialog";

export default function ArchiveExportNotices() {
  const session = useAuthSession();
  const { currentUser } = useCurrentUser();
  const owner = currentUser && clipOwnerId();
  const copy = useLocaleText("archiveClips");
  const controller = useArchiveExport();
  const [ready, setReady] = useState([]);
  const [dialog, setDialog] = useState("");
  const [host, setHost] = useState(null);
  useEffect(() => {
    const hostChanged = () => setHost(document.fullscreenElement || document.body);
    document.addEventListener("fullscreenchange", hostChanged);
    hostChanged();
    return () => document.removeEventListener("fullscreenchange", hostChanged);
  }, []);
  useEffect(() => {
    if (!session || !owner) return;
    const misses = new Map(), current = captureAuthSession();
    let timer, controller, stopped = false;
    function schedule(delay = 1200) {
      clearTimeout(timer);
      if (!stopped && document.visibilityState !== "hidden" && pendingClipNotices().length) timer = setTimeout(poll, delay);
    }
    async function poll() {
      if (controller || stopped || document.visibilityState === "hidden") return;
      const ids = pendingClipNotices();
      if (!ids.length) return;
      controller = new AbortController();
      let delay = 30000;
      try {
        const { items } = await apiFetch(`/archive/exports/activity?ids=${ids.join(",")}`, { signal: controller.signal });
        if (stopped || !current() || owner !== clipOwnerId()) return;
        window.dispatchEvent(new CustomEvent(activitySnapshot, { detail: items }));
        const observed = new Set(pendingClipNotices(owner));
        const byId = new Map(items.map(row => [row.id, row]));
        for (const id of ids) {
          if (!observed.has(id)) continue;
          const row = byId.get(id);
          if (!row) {
            const count = (misses.get(id) || 0) + 1;
            misses.set(id, count);
            if (count >= 3) changeClipNotice(id, false);
            continue;
          }
          misses.delete(id);
          if (row.download_ready) changeClipNotice(id, true, row);
          else if (!activeClipStatuses.has(row.status)) changeClipNotice(id, false);
        }
        if (items.some(row => activeClipStatuses.has(row.status))) delay = 4000;
      } catch (_) { /* A slow/offline server is not a failed export. */ }
      finally { controller = null; schedule(delay); }
    }
    function refresh() {
      setReady(clipNotices(owner).filter(row => row.ready));
      schedule();
    }
    const storage = event => { if (!event.key || event.key === activityKey + owner) refresh(); };
    window.addEventListener(activityChanged, refresh);
    window.addEventListener("storage", storage);
    document.addEventListener("visibilitychange", refresh);
    refresh();
    return () => {
      stopped = true; clearTimeout(timer); controller?.abort();
      document.removeEventListener("visibilitychange", refresh);
      window.removeEventListener(activityChanged, refresh); window.removeEventListener("storage", storage);
    };
  }, [session, owner]);

  function dismiss(id) { changeClipNotice(id, false); setReady(list => list.filter(item => item.id !== id)); }
  function open(id) {
    if (window.dispatchEvent(new CustomEvent(archiveClipOpen, { cancelable: true, detail: id }))) setDialog(id);
    dismiss(id);
  }
  return session && owner && host ? createPortal(<>
    {dialog ? <ArchiveExportDialog key={dialog} controller={controller} initialJob={dialog} onClose={() => setDialog("")} /> : null}
    {ready.length ? <div className="archiveClipReadyToast" role="status">
      <strong>{ready[0].is_package ? copy.packageReadyToDownload : copy.readyToDownload}</strong>
      <div className="archiveClipToastActions">
        <button type="button" className="archiveClipToastOpen" onClick={() => open(ready[0].id)}>{ready[0].is_package ? copy.openPackage : copy.openReady}</button>
        <ArchiveClipCloseButton className="archiveClipToastClose" label={copy.close} onClick={() => dismiss(ready[0].id)} />
      </div>
    </div> : null}
  </>, host) : null;
}
