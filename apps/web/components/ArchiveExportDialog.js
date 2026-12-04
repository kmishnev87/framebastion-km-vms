"use client";

import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { useI18n, useLocaleText } from "../lib/i18n";
import { archiveExportInstant, buildArchiveExportPayload, buildArchivePackagePayload, formatBytes, clipDurationSeconds, formatClipDuration,
  getArchiveExportLimits, previewArchiveExport, previewArchivePackage, normalizeArchiveExportError, archiveExportStatusMessage } from "../lib/archiveExports";
import { selectedArchiveCameraIds } from "../lib/archiveExportSelection";
import { archiveEndWallText } from "../lib/archiveExportEnd";
import { productInstantInputValue } from "../lib/timezone";
import { archiveClipOpen } from "../lib/archiveExportActivity";
import ArchiveExportResult from "./ArchiveExportResult";
import ArchiveExportEndField from "./ArchiveExportEndField";
import ProductDateTimeField from "./ProductDateTimePicker";
import { ArchiveCameraPicker, ArchivePackageCameras, packageLabel, packageReadyLabel } from "./ArchiveExportCameras";
import { OperationDialog, useModalBodyScrollLock } from "./OperationFeedback";

const clipPeriod = clip => [clip.start_ts, clip.end_ts].filter(Boolean).map(value => value.replace("T", " ")).join(" — ");

export function ArchiveClipCloseButton({ className, label, onClick, disabled }) {
  return <button className={`archiveClipHeaderIcon ${className}`} type="button" onClick={onClick} disabled={disabled} aria-label={label} title={label}>
    <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" aria-hidden="true">
      <path d="m6 6 8 8m0-8-8 8" />
    </svg>
  </button>;
}

// Entry points own separate drafts. Presentation is shared, never their context.
export default function ArchiveExportDialog({ draft, onDraftChange, onClose, cameras = [], controller, formatInput = value => value || "", source,
  productTimezone = "UTC", workspaceRef, onPreviewChange, initialJob = "" }) {
  const copy = useLocaleText("archiveClips");
  const { locale } = useI18n();
  const [localDraft, setLocalDraft] = useState({ cameraId: "", reason: "", startTs: "", endTs: "" });
  const fields = draft || localDraft;
  const edit = onDraftChange || setLocalDraft;
  const [mode, setMode] = useState(initialJob ? "saved" : "new");
  const [deleteTarget, setDeleteTarget] = useState(null);
  const [deleteFailed, setDeleteFailed] = useState(false);
  const [limit, setLimit] = useState(86400);
  const [portableSupported, setPortableSupported] = useState(false);
  const [previewState, setPreviewState] = useState(null);
  const [endFeedback, setEndFeedback] = useState("");
  const [endPending, setEndPending] = useState(false);
  const [startPending, setStartPending] = useState(false);
  const [startInvalid, setStartInvalid] = useState(false);
  const infoId = useId();
  const startId = useId();
  const [top, setTop] = useState(null);
  const modalRef = useRef(null);
  const headerRef = useRef(null);
  const clipListRef = useRef(null);
  const closeRef = useRef(onClose);
  const deleteTriggerRef = useRef(null);
  const deleteOpenRef = useRef(false);
  const confirmingDelete = Boolean(deleteTarget);
  deleteOpenRef.current = confirmingDelete;
  const bindClipBackdrop = useCallback(node => node?.toggleAttribute("inert", confirmingDelete), [confirmingDelete]);
  const multiPicker = source === "chronology";
  const controllerRef = useRef(controller);
  controllerRef.current = controller;
  closeRef.current = onClose;
  const { busy, deleteBusy, job, recent, recentState, recentTotal, loadRecent, selectReady, remove } = controller;
  const start = archiveExportInstant(fields.startTs, productTimezone);
  const end = archiveExportInstant(fields.endTs, productTimezone);
  const maxEnd = start + limit * 1000;
  const validRange = Number.isFinite(start) && Number.isFinite(end) && end > start && end <= maxEnd;
  const cameraIds = multiPicker ? selectedArchiveCameraIds(cameras, fields.cameraIds ?? (fields.cameraId ? [fields.cameraId] : []))
    : fields.cameraId ? [String(fields.cameraId)] : [];
  const cameraKey = cameraIds.join(",");
  const isPackage = cameraIds.length > 1;
  const selectionKey = validRange && cameraKey ? `${cameraKey}|${start}|${end}` : "";
  const preview = previewState?.key === selectionKey ? previewState.data : null;
  const previewError = previewState?.key === selectionKey ? previewState.error : "";
  const canCreate = Boolean(!startPending && !startInvalid && !endPending && validRange && (isPackage ? preview?.exportable_count : preview?.recorded_seconds)
    && preview?.can_start !== false && !previewError);
  const formatField = draft ? formatInput : value => productInstantInputValue(value, productTimezone) || (value || "");
  const limitLabel = Number.isFinite(maxEnd) ? archiveEndWallText(productInstantInputValue(new Date(maxEnd), productTimezone)) : "";
  const limitCopy = startInvalid ? copy.invalidTime : endFeedback ? copy[endFeedback] : limitLabel ? copy.endLatest : copy.range;

  useModalBodyScrollLock(true);

  useLayoutEffect(() => {
    if (confirmingDelete || !deleteTriggerRef.current) return;
    const trigger = deleteTriggerRef.current;
    deleteTriggerRef.current = null;
    const target = trigger.isConnected && !trigger.disabled
      ? trigger : modalRef.current?.querySelector('[role="tab"][aria-selected="true"]');
    target?.focus({ preventScroll: true });
  }, [confirmingDelete]);

  useLayoutEffect(() => {
    const workspace = workspaceRef?.current;
    if (!workspace) return;
    const measure = () => setTop(Math.max(0, workspace.getBoundingClientRect().top));
    const observer = new ResizeObserver(measure);
    observer.observe(workspace);
    if (workspace.previousElementSibling) observer.observe(workspace.previousElementSibling);
    if (workspace.parentElement) observer.observe(workspace.parentElement);
    window.addEventListener("resize", measure);
    document.addEventListener("fullscreenchange", measure);
    window.addEventListener("scroll", measure, true);
    measure();
    return () => { observer.disconnect(); window.removeEventListener("resize", measure);
      document.removeEventListener("fullscreenchange", measure); window.removeEventListener("scroll", measure, true); };
  }, [workspaceRef]);

  useEffect(() => {
    loadRecent();
    if (initialJob) selectReady(initialJob, { refresh: true });
    else if (!busy) selectReady("");
    let active = true;
    if (!initialJob) getArchiveExportLimits().then(data => { if (active) {
      setLimit(data.max_duration_seconds); setPortableSupported(data.portable_timeline_exports === true);
    } });
    const previous = document.activeElement;
    const first = modalRef.current?.querySelector(initialJob ? '[aria-selected="true"]' : "[data-clip-camera-trigger]:not([disabled]), select:not([disabled])");
    (first || modalRef.current?.querySelector(".archiveClipClose"))?.focus({ preventScroll: true });
    const show = event => {
      if (event.defaultPrevented) return;
      event.preventDefault();
      if (deleteOpenRef.current) return;
      setMode("saved");
      controllerRef.current.selectReady(event.detail, { refresh: true });
    };
    const handleKey = (event) => {
      if (deleteOpenRef.current) return;
      if (event.key === "Escape" && event.target instanceof Element && event.target.closest('[data-clip-picker-open="true"]')) return;
      if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); closeRef.current?.(); }
      if (event.key !== "Tab") return;
      if (event.target instanceof Element && event.target.closest("[data-product-picker]")) return;
      const elements = Array.from(modalRef.current?.querySelectorAll('button:not([disabled]), input:not([disabled]), select:not([disabled]), summary') || []).filter((element) => element.getClientRects().length);
      const first = elements[0], last = elements[elements.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
    };
    document.addEventListener("keydown", handleKey, true);
    window.addEventListener(archiveClipOpen, show);
    return () => { active = false; window.removeEventListener(archiveClipOpen, show);
      document.removeEventListener("keydown", handleKey, true);
      if (source !== "event" && previous?.isConnected) previous.focus?.({ preventScroll: true }); };
  }, []);

  useEffect(() => {
    if (mode !== "new" || !selectionKey) return;
    const request = new AbortController();
    const timer = setTimeout(async () => {
      try {
        const data = await (isPackage ? previewArchivePackage(cameraIds, start, end, request.signal)
          : previewArchiveExport(cameraIds[0], start, end, request.signal));
        if (!request.signal.aborted) setPreviewState({ key: selectionKey, data });
      } catch (error) {
        if (!request.signal.aborted) setPreviewState({ key: selectionKey, error: normalizeArchiveExportError(error.message) });
      }
    }, 420);
    return () => { clearTimeout(timer); request.abort(); };
  }, [mode, selectionKey]);

  useLayoutEffect(() => {
    onPreviewChange?.(mode === "new" ? { start: validRange ? start : null, end: validRange ? end : null, cameraIds } : null);
  }, [onPreviewChange, mode, start, end, cameraKey, validRange]);
  useLayoutEffect(() => () => onPreviewChange?.(null), [onPreviewChange]);

  useEffect(() => {
    const list = clipListRef.current;
    const selected = list?.querySelector('[aria-pressed="true"]');
    if (!selected || !list) return;
    const item = selected.getBoundingClientRect(), viewport = list.getBoundingClientRect();
    if (item.top < viewport.top) list.scrollTop -= viewport.top - item.top;
    else if (item.bottom > viewport.bottom) list.scrollTop += item.bottom - viewport.bottom;
  }, [job?.id, mode, recent.length]);

  function switchMode(next) {
    if (busy || deleteBusy) return;
    if (next === "saved") onPreviewChange?.(null);
    if (next === "new") selectReady("");
    setStartPending(false); setStartInvalid(false);
    setEndPending(false);
    setMode(next);
  }
  function change(field, value) {
    const patch = { [field]: value };
    if (field === "startTs") {
      const next = archiveExportInstant(value, productTimezone);
      setEndPending(false);
      if (value && !Number.isFinite(next)) setEndFeedback("invalidTime");
      else if (Number.isFinite(next) && fields.endTs && !(end > next)) {
        patch.endTs = "";
        setEndFeedback("endReset");
      } else if (Number.isFinite(next) && end > next + limit * 1000) {
        patch.endTs = new Date(next + limit * 1000).toISOString();
        setEndFeedback("endClamped");
      } else setEndFeedback("");
    }
    edit(previous => ({ ...previous, ...patch }));
  }

  function commitEnd({ state, instant }) {
    setEndFeedback({ invalid: "endInvalidInput", tooEarly: "endEarlier", clamped: "endClamped" }[state] || "");
    edit(previous => ({ ...previous, endTs: Number.isFinite(instant) ? new Date(instant).toISOString() : "" }));
  }

  async function create() {
    if (!canCreate) return;
    const range = { ...fields, startTs: new Date(start).toISOString(), endTs: new Date(end).toISOString() };
    // Keep working with NAS versions that advertised chronology as an opt-in.
    const payload = isPackage ? buildArchivePackagePayload({ ...range, cameraIds, portable: portableSupported }) : buildArchiveExportPayload({ ...range, cameraId: cameraIds[0] });
    const result = await controller.prepare(payload);
    if (result?.job) { setMode("saved"); selectReady(result.job.id, { refresh: true }); }
  }

  function requestDelete(event) {
    if (!job?.id) return;
    deleteTriggerRef.current = event.currentTarget;
    setDeleteFailed(false);
    setDeleteTarget(job);
  }

  async function confirmDelete() {
    if (!deleteTarget || deleteBusy) return;
    setDeleteFailed(false);
    if (await remove(deleteTarget.id)) setDeleteTarget(null);
    else setDeleteFailed(true);
  }

  const ordered = job && !recent.some(row => row.id === job.id) ? [job, ...recent] : recent;
  const packagePreviewRows = isPackage ? (preview?.items || cameras.filter(camera => cameraIds.includes(String(camera.id)))
    .map(camera => ({ camera_id: camera.id, label: camera.name, status: "checking" }))) : null;

  return <>
  <div ref={bindClipBackdrop} className={`modalBackdrop${top != null ? " archiveClipAnchoredBackdrop" : ""}`} data-clip-source={source}
    style={top != null ? { "--clip-top": `${top}px` } : undefined}>
    <div className="modal archiveExportModal archiveClipDialog" role="dialog" aria-modal={confirmingDelete ? undefined : true} aria-labelledby="archive-clip-title" data-source={source} ref={modalRef}>
      <header className="modalHeader" ref={headerRef}>
        <div><h2 className="archiveExportTitle" id="archive-clip-title">{copy.title}</h2>{source && <span className="archiveClipSource">{source === "event" ? copy.fromEvent : source === "chronology" ? copy.fromChronology : copy.fromRecordings}</span>}</div>
        <details className="archiveClipHelp">
          <summary className="archiveClipHeaderIcon" aria-label={copy.help} title={copy.help}>
            <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" aria-hidden="true">
              <circle cx="10" cy="10" r="7" /><circle cx="10" cy="6.8" r="0.9" fill="currentColor" stroke="none" /><path d="M10 9.5v4" />
            </svg>
          </summary>
          <div><strong>{copy.help}</strong><p>{copy.helpBody}</p><p>{copy.retention}</p></div>
        </details>
        <ArchiveClipCloseButton className="archiveClipClose" label={copy.close} onClick={onClose} disabled={deleteBusy} />
      </header>
      <div className="archiveClipTabs" role="tablist" aria-label={copy.title}>
        {draft && <button type="button" role="tab" aria-selected={mode === "new"} aria-controls="archive-clip-panel" className={mode === "new" ? "isActive" : ""} onClick={() => switchMode("new")} disabled={busy || deleteBusy}>{copy.newClip}</button>}
        <button type="button" role="tab" aria-selected={mode === "saved"} aria-controls="archive-clip-panel" className={mode === "saved" ? "isActive" : ""} onClick={() => switchMode("saved")} disabled={busy || deleteBusy}>{copy.saved} ({recentTotal})</button>
      </div>
      <div className={`archiveClipPanel${mode === "saved" ? " archiveClipSavedPanel" : ""}`} id="archive-clip-panel" role="tabpanel">
        {mode === "new" ? <>
          <div className="archiveExportFields">
            {multiPicker ? <ArchiveCameraPicker cameras={cameras} cameraIds={cameraIds} disabled={busy} copy={copy}
              onChange={value => change("cameraIds", value)} /> :
              <label className="archiveExportField"><span>{copy.camera}</span><select className="select" value={fields.cameraId} onChange={(event) => change("cameraId", event.target.value)} disabled={busy}>
                <option value="">{copy.pickCamera}</option>{cameras.map((camera) => <option key={camera.id} value={camera.id}>{camera.name}{camera.deleted ? ` (${copy.cameraDeletedMark})` : ""}</option>)}
              </select></label>}
            <label className="archiveExportField"><span>{copy.reason}</span><input className="input" value={fields.reason} onChange={(event) => change("reason", event.target.value)} disabled={busy} maxLength={500} /></label>
            <div className="archiveExportField">
              <label htmlFor={startId}>{copy.start}</label>
              <ProductDateTimeField mode="datetime" value={formatField(fields.startTs)} label={copy.start} zone={productTimezone}
                fieldId={startId} disabled={busy} allowEmpty portalRef={modalRef} headerRef={headerRef} aria-describedby={infoId}
                placeholder={copy.endPlaceholder} onValidity={valid => setStartInvalid(!valid)} onPending={setStartPending}
                validate={value => Number.isFinite(archiveExportInstant(value, productTimezone))}
                onChange={value => change("startTs", value)}/>
            </div>
            <ArchiveExportEndField start={start} end={end} max={maxEnd} zone={productTimezone} locale={locale}
              disabled={busy} copy={copy} descriptionId={infoId} containerRef={modalRef} headerRef={headerRef} onCommit={commitEnd}
              onPending={setEndPending} invalid={endFeedback === "endInvalidInput" || endFeedback === "endEarlier"} />
          </div>
          <div className="archiveClipFormStatus">
            <p id={infoId} className="archiveClipLimit" role="status" data-end-feedback={endFeedback || undefined}>
              {limitCopy.replace("{limit}", limitLabel)}
            </p>
          </div>
          {isPackage ? <div className="archiveClipPlan archiveClipPackagePlan">
            <dl>
              <div><dt>{copy.selectedDuration}</dt><dd>{formatClipDuration(validRange ? (end - start) / 1000 : null)}</dd></div>
              <div><dt>{copy.filesInPackage}</dt><dd data-package-count>{preview ? `${preview.exportable_count} / ${cameraIds.length}` : "—"}</dd></div>
              <div><dt>{portableSupported ? copy.portableSourceEstimate : copy.estimate}</dt><dd>{preview?.estimated_bytes ? `≈ ${formatBytes(preview.estimated_bytes)}` : "—"}</dd></div>
            </dl>
            <ArchivePackageCameras items={packagePreviewRows} preview copy={copy} />
            <small role="status">{(Object.hasOwn(copy, previewError) ? copy[previewError] : previewError) || (preview ? !preview.exportable_count
              ? preview.items.some(item => item.status === "failed") ? copy.package_sources_unavailable : copy.package_no_recordings
              : preview.can_start === false ? copy.noSpace : preview.estimate_exceeds_budget ? copy.spaceWarning : portableSupported ? copy.portablePackageHint : copy.packageSkips
              : validRange ? copy.checkingCoverage : copy.pickRange)}</small>
          </div> : <div className="archiveClipPlan" aria-live="polite">
            <dl><div><dt>{copy.selectedDuration}</dt><dd>{formatClipDuration(validRange ? (end - start) / 1000 : null)}</dd></div>
              <div><dt>{copy.expectedDuration}</dt><dd>{formatClipDuration(preview?.recorded_seconds)}</dd></div>
              <div><dt>{copy.gapDuration}</dt><dd>{preview ? preview.gap_seconds ? formatClipDuration(preview.gap_seconds) : "0:00" : "—"}</dd></div>
              <div><dt>{copy.estimate}</dt><dd>{preview?.estimated_bytes ? `≈ ${formatBytes(preview.estimated_bytes)}` : "—"}</dd></div></dl>
            <div className="archiveClipCoverage" aria-label={copy.gapDuration}>{preview?.episodes?.map((row, i) => <i key={i} style={{
              left: `${(Date.parse(row.start_utc) - start) / (end - start) * 100}%`, width: `${row.seconds * 100000 / (end - start)}%`,
            }} />)}</div>
            <small>{previewError || (preview ? !preview.recorded_seconds ? copy.noFootage : preview.can_start === false ? copy.noSpace
              : preview.estimate_exceeds_budget ? copy.spaceWarning : preview.coverage_truncated ? copy.coveragePartial : copy.gapsOmitted
              : selectionKey ? copy.checkingCoverage : copy.pickRange)}</small>
          </div>}
        </> : <>
          <div className="archiveClipListPane" ref={clipListRef} aria-label={copy.saved}>
            <div className="archiveClipList">{ordered.map(item => <button key={item.id} type="button"
            className="archiveClipListRow" aria-pressed={job?.id === item.id} disabled={deleteBusy || busy}
            onClick={() => selectReady(item.id)}>
            <span><strong className="archiveClipCameraName">{item.package ? packageLabel(item.package, copy) : item.camera?.label || copy.camera}</strong><small>{clipPeriod(item)}</small></span>
            <span className="archiveClipListStatus" data-status={item.status}>
              {item.package && item.status === "done" ? packageReadyLabel(item.package, copy) : copy[`state_${item.status}`] || archiveExportStatusMessage(item.status)}
              {item.status === "running" ? ` · ${item.progress_percent || 0}%` : ""}</span>
            </button>)}</div>
            <div className="archiveClipListState">
              {recentState === "loading" ? copy.loading : recentState === "error" ? <button type="button" className="button secondary" onClick={() => loadRecent()}>{copy.retry}</button> : recent.length < recentTotal ? <button type="button" className="button secondary" onClick={() => loadRecent({ append: true })}>{copy.more} ({recent.length}/{recentTotal})</button> : !recent.length ? copy.empty : copy.retention}
            </div>
          </div>
          <div className="archiveClipSavedFacts">
            <dl><div className="archiveClipSavedCamera"><dt>{job?.package ? copy.cameras : copy.camera}</dt><dd>{job?.package ? packageLabel(job.package, copy) : job?.camera?.label || "—"}</dd></div><div><dt>{copy.size}</dt><dd>{job?.output_size_bytes != null ? formatBytes(job.output_size_bytes) : "—"}</dd></div><div><dt>{job?.package ? copy.filesInPackage : copy.duration}</dt><dd>{job?.package ? `${job.package.ready_count} / ${job.package.selected_count}` : formatClipDuration(clipDurationSeconds(job))}</dd></div><div><dt>{copy.period}</dt><dd>{job ? clipPeriod(job) : "—"}</dd></div></dl>
            {job?.package && <ArchivePackageCameras items={job.package.items} copy={copy} />}
            {job?.package?.mode === "chronology" && job.download_ready && <small className="archiveClipLimit">{copy.portableOpenHint}</small>}
            <span className="archiveExportFile" title={job?.filename || ""}>{job?.filename || "\u00a0"}</span>
          </div>
        </>}
      </div>
      <ArchiveExportResult controller={controller} mode={mode} onCreate={create}
        canCreate={canCreate} onRequestDelete={requestDelete} />
    </div>
  </div>
  <OperationDialog dialog={deleteTarget ? {
    id: "archive-clip-delete", title: deleteTarget.package ? copy.deletePackageTitle : copy.deleteTitle,
    message: deleteTarget.package ? copy.deletePackageConfirm : copy.deleteConfirm,
    presentation: "compact-confirmation", tone: "error", confirmTone: "danger", showHeaderClose: false,
    busy: deleteBusy, cancelLabel: copy.cancel, confirmLabel: copy.deleteAction, onConfirm: confirmDelete,
    content: <>
      <div className="archiveClipDeleteSelection">
        <strong className="archiveClipCameraName">{deleteTarget.package ? packageLabel(deleteTarget.package, copy) : deleteTarget.camera?.label || copy.camera}</strong>
        <span>{clipPeriod(deleteTarget)}</span>
      </div>
      <p className="archiveClipDeleteStatus" data-error={deleteFailed || undefined} role="status">{deleteBusy ? copy.deleting : deleteFailed ? (deleteTarget.package ? copy.deletePackageFailed : copy.deleteFailed) : null}</p>
    </>,
  } : null} onClose={() => { if (!deleteBusy) setDeleteTarget(null); }} />
  </>;
}
