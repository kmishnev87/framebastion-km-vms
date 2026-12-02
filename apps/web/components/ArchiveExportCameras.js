"use client";

import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { formatBytes, formatClipDuration } from "../lib/archiveExports";

export function ArchiveCameraPicker({ cameras, cameraIds, onChange, disabled, copy }) {
  const [open, setOpen] = useState(false);
  const root = useRef(null), trigger = useRef(null), all = useRef(null);
  const menuId = useId();
  const selected = new Set(cameraIds);
  const allSelected = cameras.length > 0 && selected.size === cameras.length;
  const single = cameras.find(camera => selected.has(String(camera.id)));
  const caption = !cameras.length ? copy.workspaceCameraNeeded : !cameraIds.length ? copy.pickCameras
    : allSelected && cameras.length > 1 ? copy.allCameras : cameraIds.length === 1 ? single?.name
      : copy.selectedCameras.replace("{count}", cameraIds.length);

  useLayoutEffect(() => {
    if (all.current) all.current.indeterminate = !allSelected && cameraIds.length > 0;
  }, [open, allSelected, cameraIds.length]);

  useEffect(() => {
    if (!open) return;
    if (disabled) { setOpen(false); return; }
    const pointerDown = event => { if (!root.current?.contains(event.target)) setOpen(false); };
    document.addEventListener("pointerdown", pointerDown, true);
    return () => document.removeEventListener("pointerdown", pointerDown, true);
  }, [open, disabled]);

  function toggleCamera(id) {
    if (selected.has(id)) selected.delete(id);
    else selected.add(id);
    onChange(cameras.map(camera => String(camera.id)).filter(value => selected.has(value)));
  }

  return <div ref={root} className="archiveClipCameraPicker archiveExportField" data-clip-picker-open={open ? "true" : undefined}
    onBlur={event => { if (!event.currentTarget.contains(event.relatedTarget)) setOpen(false); }}
    onKeyDown={event => {
      if (event.key !== "Escape" || !open) return;
      event.preventDefault(); event.stopPropagation(); setOpen(false); trigger.current?.focus();
    }}>
    <span id={`${menuId}-label`}>{copy.cameras}</span>
    <button ref={trigger} className="select archiveClipPickerTrigger" data-clip-camera-trigger type="button"
      aria-expanded={open} aria-controls={open ? menuId : undefined} aria-labelledby={`${menuId}-label ${menuId}-value`}
      disabled={disabled || !cameras.length} onClick={() => setOpen(value => !value)}>
      <span id={`${menuId}-value`} title={caption}>{caption}</span>
      <svg viewBox="0 0 16 16" aria-hidden="true"><path d="m4 6 4 4 4-4" /></svg>
    </button>
    {open && <div className="archiveClipPickerMenu" id={menuId} role="group" aria-labelledby={`${menuId}-label`}>
      <label className="archiveClipPickerAll"><input ref={all} type="checkbox" checked={allSelected}
        onChange={() => onChange(allSelected ? [] : cameras.map(camera => String(camera.id)))} /><span>{copy.allCameras}</span></label>
      {cameras.map(camera => {
        const id = String(camera.id), label = `${camera.name}${camera.deleted ? ` (${copy.cameraDeletedMark})` : ""}`;
        return <label key={id}><input type="checkbox" checked={selected.has(id)} onChange={() => toggleCamera(id)} />
          <span title={label}>{label}</span></label>;
      })}
    </div>}
  </div>;
}

export function packageLabel(summary, copy) {
  return summary ? copy.packageCount.replace("{count}", summary.selected_count) : copy.packageName;
}

export function packageReadyLabel(summary, copy) {
  return copy.packageReadyCount.replace("{ready}", summary.ready_count).replace("{count}", summary.selected_count);
}

function itemLabel(item, copy, preview) {
  if (item.status === "no_recordings") return copy.cameraNoFootage;
  if (item.status === "failed") return item.error_code === "insufficient_export_space" ? copy.noSpace
    : item.error_code === "source_missing" || item.error_code === "invalid_source_recording" ? copy.cameraUnavailable : copy.cameraRenderFailed;
  if (item.status === "checking") return "—";
  if (preview || item.status === "ready") return formatClipDuration(preview ? item.recorded_seconds : item.output_duration_seconds);
  return copy[`state_${item.status}`] || "—";
}

export function ArchivePackageCameras({ items, preview = false, copy }) {
  return <ul className="archiveClipPackageCameras" aria-label={copy.cameras}>
    {items.map(item => <li key={item.camera_id} data-camera-id={item.camera_id} data-status={item.status}>
      <strong className="archiveClipCameraName" title={item.label}>{item.label}</strong>
      <span>{itemLabel(item, copy, preview)}
        {preview && item.status === "queued" && item.estimated_bytes ? ` · ≈ ${formatBytes(item.estimated_bytes)}` : ""}</span>
    </li>)}
  </ul>;
}
