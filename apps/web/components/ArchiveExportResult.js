"use client";

import { useI18n, useLocaleText } from "../lib/i18n";
import { activeClipStatuses } from "../lib/archiveExportActivity";

export default function ArchiveExportResult({ controller, mode, onCreate, canCreate, onRequestDelete }) {
  const copy = useLocaleText("archiveClips");
  const { text } = useI18n();
  const { job, status, phase, busy, transferBusy, deleteBusy, download, resume, queueAction } = controller;
  const active = activeClipStatuses.has(job?.status);
  return <div className="archiveExportResult" data-export-phase={phase}>
    <div className={`archiveClipNotice ${phase === "error" ? "isError" : ""}`} role="status" aria-live="polite">
      {status ? (Object.hasOwn(copy, status) ? copy[status] : text(status)) : "\u00a0"}
    </div>
    <div className="archiveClipActions">
      {mode === "new" ? <>
        <span /><span /><button type="button" className="button secondary archiveClipMainAction" onClick={onCreate} disabled={!canCreate || busy}>{busy ? copy.submitting : copy.create}</button>
      </> : <>
        {job?.can_cancel && active ? <button type="button" className="button secondary archiveClipMainAction" onClick={() => queueAction("cancel")} disabled={busy || deleteBusy}>{copy.cancelJob}</button>
          : job?.can_retry ? <button type="button" className="button secondary archiveClipMainAction" onClick={() => queueAction("retry")} disabled={busy || deleteBusy}>{copy.retryJob}</button>
          : !job?.package && (job?.can_resume || (job?.status === "done" && job.clip_ready && !job.manifest_ready)) ? <button type="button" className="button secondary archiveClipMainAction" onClick={resume} disabled={busy || deleteBusy}>{copy.resume}</button>
          : <button type="button" className="button secondary archiveClipMainAction" onClick={() => download()} disabled={!job?.download_ready || transferBusy || deleteBusy}>{job?.package ? copy.downloadPackage : copy.download}</button>}
        <button type="button" className="button secondary" onClick={() => download(true)} disabled={!job?.download_ready || transferBusy || deleteBusy}>{job?.package ? copy.packagePassport : copy.passport}</button>
        <button type="button" className="button secondary archiveClipDelete" onClick={onRequestDelete} disabled={!job || active || busy || transferBusy || deleteBusy}>{job?.package ? copy.deletePackage : copy.delete}</button>
      </>}
    </div>
  </div>;
}
