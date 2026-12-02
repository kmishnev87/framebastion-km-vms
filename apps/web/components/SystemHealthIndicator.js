"use client";

import Link from "next/link";
import { useEffect, useState, useSyncExternalStore } from "react";
import { captureAuthSession, getSystemRuntimeStatus } from "../lib/api";
import { useAuthSession } from "../lib/useAuthSession";
import { useI18n } from "../lib/i18n";
import { formatProductDateTime } from "../lib/timezone";
import { RUNTIME_STATUS_FRESHNESS_MS, runtimeHealthStore } from "../lib/runtimeStatusCache";
import {
  buildDashboardStatusSummary,
  runtimeStatusUserIdentity,
  shouldStopRuntimeStatusPolling,
  systemHealthIndicatorModel,
  userCanReadRuntimeStatus,
} from "../lib/operatorWarnings";

const REFRESH_MS = 30000;
const RUNTIME_EVENTS = ["kmvms:camera-runtime-changed", "kmvms:live-runtime-changed", "kmvms:storage-runtime-changed"];
const emptySnapshot = () => null;

export function useSystemHealthStatus(currentUser, { enabled = true, overview = true } = {}) {
  const canRead = userCanReadRuntimeStatus(currentUser);
  const identity = canRead
    ? JSON.stringify([runtimeStatusUserIdentity(currentUser), currentUser.role, [...currentUser.permissions].sort()])
    : null;
  const session = useAuthSession();
  const snapshot = useSyncExternalStore(runtimeHealthStore.subscribe, () => runtimeHealthStore.read(identity, session), emptySnapshot);
  const report = snapshot?.report;
  const accessDenied = Boolean(snapshot?.denied);
  const [failedScope, setFailedScope] = useState(null);
  const [, tick] = useState(0);

  useEffect(() => { runtimeHealthStore.select(identity, session); }, [identity, session]);

  const expiresAt = report ? report.confirmedAt + RUNTIME_STATUS_FRESHNESS_MS : null;
  useEffect(() => {
    const remaining = expiresAt == null ? 0 : expiresAt - Date.now();
    if (remaining <= 0) return;
    const timer = setTimeout(() => tick(value => value + 1), remaining);
    return () => clearTimeout(timer);
  }, [expiresAt]);

  useEffect(() => {
    if (!enabled || !canRead || !session || accessDenied) return;
    const scope = runtimeHealthStore.read(identity, session)?.scope;
    if (!scope) return;
    const ownsSession = captureAuthSession();
    let active = true;
    let timer = null;
    let refreshTimer = null;
    let inFlight = false;
    let refreshPending = false;
    let denied = false;
    const ownsRequest = () => active && ownsSession() && runtimeHealthStore.read(identity, session)?.scope === scope;

    async function loadStatus({ force = false } = {}) {
      if (denied || !ownsRequest()) return false;
      if (globalThis.document?.hidden) return true;
      if (inFlight) { refreshPending ||= force; return true; }
      inFlight = true;
      try {
        const data = await getSystemRuntimeStatus({ force, overview });
        if (ownsRequest()) {
          if (!Number.isFinite(Date.parse(data?.generated_at_utc || data?.generated_at)) || !data?.domains) {
            throw new Error("Missing runtime report");
          }
          runtimeHealthStore.accept(scope, data, buildDashboardStatusSummary(data, { problemLimit: overview ? undefined : Infinity }), overview);
          setFailedScope(null);
        }
        return true;
      } catch (error) {
        if (ownsRequest()) {
          denied = shouldStopRuntimeStatusPolling(error);
          if (denied) {
            runtimeHealthStore.deny(scope);
            if (timer) clearInterval(timer);
          } else setFailedScope(scope);
        }
        return !denied;
      } finally {
        inFlight = false;
        if (refreshPending && !denied && ownsRequest()) {
          refreshPending = false;
          refreshRuntime();
        }
      }
    }

    function refreshRuntime() {
      if (denied || !ownsRequest()) return;
      if (refreshTimer) clearTimeout(refreshTimer);
      refreshTimer = setTimeout(() => loadStatus({ force: true }), 200);
    }

    void loadStatus().then(canContinue => {
      if (canContinue && ownsRequest()) timer = setInterval(loadStatus, REFRESH_MS);
    });
    for (const event of RUNTIME_EVENTS) window.addEventListener(event, refreshRuntime);
    globalThis.document?.addEventListener("visibilitychange", refreshRuntime);
    return () => {
      active = false;
      if (timer) clearInterval(timer);
      if (refreshTimer) clearTimeout(refreshTimer);
      for (const event of RUNTIME_EVENTS) window.removeEventListener(event, refreshRuntime);
      globalThis.document?.removeEventListener("visibilitychange", refreshRuntime);
    };
  }, [accessDenied, canRead, enabled, identity, overview, session]);

  const summary = report?.summary || null;
  const stale = expiresAt != null && Date.now() >= expiresAt;
  const model = systemHealthIndicatorModel({ user: session ? currentUser : null, summary,
    runtimeStatusKnown: Boolean(report), permissionDenied: accessDenied });
  return {
    ...model,
    state: stale ? "stale" : model.state,
    checkedAt: report?.checkedAt,
    timezone: report?.timezone,
    runtimeStatus: report?.full || null,
    summary,
    accessDenied,
    stale,
    unavailable: Boolean(snapshot && failedScope === snapshot.scope),
  };
}

export default function SystemHealthIndicator({ currentUser, pathname }) {
  const { locale, t } = useI18n();
  const onReportPage = pathname === "/system-status";
  // The detailed page owns refreshes while it is open; the header only reads.
  const status = useSystemHealthStatus(currentUser, { enabled: !onReportPage });
  if (!status.visible) return null;

  const icon = status.hasProblems
    ? "/assets/icons/ui/system-status-alert.png"
    : "/assets/icons/ui/system-status-base.png";
  const stateLabel = status.stale
    ? t("nav.systemHealthStale", { time: formatProductDateTime(status.checkedAt, status.timezone, locale) })
    : t(status.state === "problem" ? "nav.systemHealthProblem"
      : status.state === "healthy" ? "nav.systemHealthHealthy" : "nav.systemHealthUnknown");

  return (
    <Link
      href="/system-status"
      className={`topNavItem systemHealthNavItem ${onReportPage ? "active" : ""} ${status.hasProblems ? "attention" : ""}`}
      title={stateLabel}
      aria-label={stateLabel}
      aria-current={onReportPage ? "page" : undefined}
      data-health-state={status.state}
    >
      <img className="topNavIconImage" src={icon} alt="" />
    </Link>
  );
}
