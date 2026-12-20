"use client";

import { useEffect, useRef, useState } from "react";
import { apiFetch, getAuthToken } from "./api";
import { useAuthSession } from "./useAuthSession";
import { archiveExportStatusMessage, downloadArchiveManifest, normalizeArchiveExportError, runArchiveExportWorkflow, saveBlobDownload, startArchiveExportDownload } from "./archiveExports";
import { activeClipStatuses, activitySnapshot, archiveRequestId, changeClipNotice } from "./archiveExportActivity";

export default function useArchiveExport() {
  const session = useAuthSession();
  const [job, setJob] = useState(null);
  const [status, setStatus] = useState("");
  const [phase, setPhase] = useState("idle");
  const [busy, setBusy] = useState(false);
  const [transferBusy, setTransferBusy] = useState(false);
  const [recent, setRecent] = useState([]);
  const [recentState, setRecentState] = useState("loading");
  const [recentTotal, setRecentTotal] = useState(0);
  const [deleteBusy, setDeleteBusy] = useState(false);
  const recentRequestRef = useRef(0);
  const recentRef = useRef([]);
  recentRef.current = recent;
  const activeRef = useRef(null);
  const selectionRef = useRef("");
  const submissionRef = useRef(null);
  const jobRef = useRef(null);
  const ownerRef = useRef({ session, generation: 0, mounted: true });
  const operationsRef = useRef(new Set());
  jobRef.current = job;

  useEffect(() => {
    const owner = ownerRef.current;
    owner.session = session; owner.generation += 1; owner.mounted = true;
    for (const controller of operationsRef.current) controller.abort();
    operationsRef.current.clear(); activeRef.current = null;
    selectionRef.current = ""; jobRef.current = null;
    submissionRef.current = null;
    setJob(null); setStatus(""); setPhase("idle"); setBusy(false); setTransferBusy(false);
    recentRequestRef.current += 1;
    setRecent([]); setRecentTotal(0); setDeleteBusy(false); setRecentState("loading");
    return () => {
      owner.mounted = false;
      for (const controller of operationsRef.current) controller.abort();
      operationsRef.current.clear(); activeRef.current = null;
    };
  }, [session]);

  useEffect(() => {
    const update = event => {
      if (!ownsSession()) return;
      const byId = new Map(event.detail.map(item => [item.id, item]));
      const updateRow = row => {
        const fresh = byId.get(row.id);
        return fresh && (fresh.status !== row.status || fresh.progress_percent !== row.progress_percent)
          ? { ...row, ...fresh, can_cancel: ["queued", "running"].includes(fresh.status) && row.can_cancel,
              can_retry: ["interrupted", "failed", "cancelled"].includes(fresh.status) || (fresh.status === "queued" && row.can_retry) } : row;
      };
      setRecent(previous => previous.map(updateRow));
      if (jobRef.current && byId.has(jobRef.current.id)) {
        const current = jobRef.current;
        if (activeClipStatuses.has(current.status) && !activeClipStatuses.has(byId.get(current.id).status)) selectReady(current.id, { refresh: true });
        else setJob(updateRow(current));
      }
    };
    window.addEventListener(activitySnapshot, update);
    return () => window.removeEventListener(activitySnapshot, update);
  }, [session]);

  function ownsSession() {
    return Boolean(session && ownerRef.current.mounted && ownerRef.current.session === session && getAuthToken() === session);
  }

  function beginOperation() {
    if (!ownsSession()) return null;
    const generation = ownerRef.current.generation;
    const controller = new AbortController();
    operationsRef.current.add(controller);
    return { controller, signal: controller.signal,
      isCurrent: () => !controller.signal.aborted && ownsSession() && ownerRef.current.generation === generation,
      finish: () => operationsRef.current.delete(controller) };
  }

  async function loadRecent({ append = false } = {}) {
    const operation = beginOperation();
    if (!operation) return;
    const requestId = ++recentRequestRef.current;
    const offset = append ? recentRef.current.length : 0;
    setRecentState("loading");
    try {
      const result = await apiFetch(`/archive/exports?saved_only=true&limit=20&offset=${offset}&include_packages=true`, { signal: operation.signal });
      if (!operation.isCurrent() || requestId !== recentRequestRef.current) return;
      setRecent((previous) => append ? [...previous, ...(result?.items || []).filter((item) => !previous.some((old) => old.id === item.id))] : result?.items || []);
      setRecentTotal(Number(result?.total || 0));
      setRecentState("ready");
    } catch (_) { if (operation.isCurrent() && requestId === recentRequestRef.current) setRecentState("error"); }
    finally { operation.finish(); }
  }

  function stopWaiting() {
    if (!ownsSession()) return;
    const controller = activeRef.current;
    if (!controller) return;
    controller.abort();
    activeRef.current = null;
    setBusy(false);
    setPhase("waiting_stopped");
    setStatus("Ожидание остановлено. Подготовка на сервере может продолжаться; «Продолжить» проверит тот же клип.");
  }

  async function prepare(payload, { resumeId } = {}) {
    if (activeRef.current) return null;
    const operation = beginOperation();
    if (!operation) return null;
    const { controller } = operation;
    activeRef.current = controller;
    const key = JSON.stringify(payload);
    const existing = resumeId || selectionRef.current === key ? jobRef.current : null;
    selectionRef.current = resumeId ? "" : key;
    if (!existing) { jobRef.current = null; setJob(null); }
    setBusy(true);
    setPhase("preparing");
    try {
      let accepted;
      if (!resumeId) {
        const requestId = submissionRef.current?.key === key ? submissionRef.current.id : archiveRequestId();
        submissionRef.current = { key, id: requestId };
        changeClipNotice(requestId);
        try {
          const packageExport = Array.isArray(payload.camera_ids) && payload.camera_ids.length > 1;
          accepted = await apiFetch(packageExport ? "/archive/exports/package" : "/archive/exports", { method: "POST", signal: operation.signal,
            headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ...payload, request_id: requestId, ...(!packageExport && { background: true }) }) });
        } catch (error) {
          if (operation.isCurrent() && error?.status >= 400 && error.status < 500) changeClipNotice(requestId, false);
          throw error;
        }
        if (!operation.isCurrent()) return null;
        jobRef.current = accepted; setJob(accepted);
        setStatus(archiveExportStatusMessage(accepted.status)); setPhase("submitted");
        submissionRef.current = null;
        void loadRecent();
        return { job: accepted };
      }
      const result = await runArchiveExportWorkflow(payload, {
        signal: controller.signal,
        isCurrent: operation.isCurrent,
        exportId: resumeId || (existing && ["queued", "running", "done"].includes(existing.status) ? existing.id : undefined),
        onStatus: (message, item) => {
          if (!operation.isCurrent()) return;
          setStatus(message);
          if (item?.id && item?.status) { jobRef.current = item; setJob(item); }
        },
      });
      if (!operation.isCurrent()) return null;
      jobRef.current = result.job;
      setJob(result.job);
      setStatus("Клип готов. Нажмите «Скачать клип».");
      setPhase("ready");
      loadRecent();
      return result;
    } catch (error) {
      if (!operation.isCurrent() || error?.name === "AbortError") return null;
      setStatus(normalizeArchiveExportError(error.message));
      setPhase("error");
      return null;
    } finally {
      operation.finish();
      if (activeRef.current === controller) {
        activeRef.current = null;
        if (operation.isCurrent()) setBusy(false);
      }
    }
  }

  async function download(manifest = false) {
    if (!jobRef.current?.download_ready || transferBusy) return;
    const operation = beginOperation();
    if (!operation) return;
    const exportId = jobRef.current.id;
    setTransferBusy(true);
    try {
      if (manifest) {
        const result = await downloadArchiveManifest(exportId, operation);
        if (!operation.isCurrent()) return;
        saveBlobDownload(result.blob, result.filename || "km-vms-clip-passport.json");
      } else {
        await startArchiveExportDownload(exportId, operation);
        if (!operation.isCurrent()) return;
        setPhase("downloading");
        setStatus("Загрузка передана браузеру. Ход, отмена и ошибки — в загрузках браузера. Готовый клип можно скачать повторно.");
      }
    } catch (error) {
      if (!operation.isCurrent() || error?.name === "AbortError") return;
      setPhase("error");
      setStatus(normalizeArchiveExportError(error.message));
    } finally { operation.finish(); if (operation.isCurrent()) setTransferBusy(false); }
  }

  async function selectReady(id, { refresh = false } = {}) {
    if (!ownsSession()) return;
    if (!id && !busy && !deleteBusy) {
      selectionRef.current = ""; jobRef.current = null;
      setJob(null); setStatus(""); setPhase("idle");
      return;
    }
    const cached = recentRef.current.find((item) => item.id === id);
    const selection = selectionRef.current = `job:${id}`;
    function show(item) {
      if (selectionRef.current !== selection) return;
      jobRef.current = item; setJob(item);
      setPhase(item?.download_ready ? "ready" : "selected");
      setStatus(item?.error_message ? normalizeArchiveExportError(item.error_message) : "");
    }
    if (cached && !refresh) { show(cached); return; }
    if (!refresh) show(null);
    const operation = beginOperation();
    if (!operation) return;
    try {
      const item = await apiFetch(`/archive/exports/${encodeURIComponent(id)}`, { signal: operation.signal });
      if (operation.isCurrent() && selectionRef.current === selection) {
        show(item);
        setRecent(previous => previous.map(row => row.id === id ? item : row));
      }
    } catch (error) {
      if (operation.isCurrent() && selectionRef.current === selection) { setPhase("error"); setStatus(normalizeArchiveExportError(error.message)); }
    } finally { operation.finish(); }
  }

  async function queueAction(action) {
    const id = jobRef.current?.id;
    if (!id || activeRef.current) return;
    const operation = beginOperation();
    if (!operation) return;
    activeRef.current = operation.controller; setBusy(true);
    try {
      const updated = await apiFetch(`/archive/exports/${encodeURIComponent(id)}/${action}`, { method: "POST", signal: operation.signal });
      if (!operation.isCurrent()) return;
      if (action === "retry" || updated.status === "cancelling") changeClipNotice(id);
      else changeClipNotice(id, false);
      if (jobRef.current?.id === id) { setJob(updated); setStatus(""); setPhase("selected"); }
      setRecent(list => list.map(row => row.id === id ? updated : row));
    } catch (error) {
      if (operation.isCurrent()) { setStatus(normalizeArchiveExportError(error.message)); setPhase("error"); void selectReady(id, { refresh: true }); }
    } finally {
      operation.finish();
      if (activeRef.current === operation.controller) { activeRef.current = null; if (operation.isCurrent()) setBusy(false); }
    }
  }

  async function remove(exportId) {
    if (busy || deleteBusy || transferBusy) return false;
    const operation = beginOperation();
    if (!operation) return false;
    setDeleteBusy(true);
    try {
      await apiFetch(`/archive/exports/${encodeURIComponent(exportId)}?confirm=true`, { method: "DELETE", signal: operation.signal });
      if (!operation.isCurrent()) return false;
      changeClipNotice(exportId, false);
      recentRequestRef.current += 1;
      if (jobRef.current?.id === exportId) {
        selectionRef.current = ""; jobRef.current = null;
        setJob(null); setStatus(""); setPhase("idle");
      }
      setRecent((items) => items.filter((item) => item.id !== exportId));
      setRecentTotal((value) => Math.max(0, value - 1));
      await loadRecent();
      return true;
    } catch (error) {
      if (operation.isCurrent()) { setStatus(normalizeArchiveExportError(error.message)); setPhase("error"); }
      return false;
    } finally { operation.finish(); if (operation.isCurrent()) setDeleteBusy(false); }
  }

  return { job, status, phase, busy, transferBusy, deleteBusy, recent, recentState, recentTotal, prepare, stopWaiting, loadRecent, download, selectReady, remove, queueAction,
           resume: () => jobRef.current?.id ? prepare({}, { resumeId: jobRef.current.id }) : null };
}
