"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { usePathname, useRouter } from "next/navigation";
import { apiFetch, canAccessPath, logoutAuthSession, getAuthToken, captureAuthSession } from "../lib/api";
import { useCurrentUser } from "../lib/currentUser";
import { useAuthSession } from "../lib/useAuthSession";
import { normalizeLocale, persistLocale, useI18n } from "../lib/i18n";
import {
  readStorageMigrationActivity,
  STORAGE_MIGRATION_ACTIVITY_EVENT,
  storageMigrationActivitySnapshot,
} from "../lib/storageOperations";
import { watchMigrationActivity } from "../lib/migrationActivityWatch";
import SystemHealthIndicator from "./SystemHealthIndicator";
import CameraEventsHub from "./CameraEventsHub";
import { OperationDialog, OperationToast } from "./OperationFeedback";

const items = [
  { href: "/cameras", labelKey: "nav.cameras", iconSrc: "/assets/icons/ui/camera.png" },
  { href: "/recordings", labelKey: "nav.recordings", iconSrc: "/assets/icons/ui/recordings.png" },
  { href: "/live", labelKey: "nav.live", iconSrc: "/assets/icons/ui/live.png" },
  { href: "/chronology", labelKey: "nav.chronology", iconSrc: "/assets/icons/ui/chronology.png" },
];

function MigrationActivityIndicator({ enabled, onStoragePage, t }) {
  const [shown, setShown] = useState(null);
  const session = useAuthSession();
  const activity = shown?.session === session ? shown?.activity : null;

  useEffect(() => {
    const setActivity = (next) => setShown({ session, activity: next });
    if (!enabled || !session) {
      setActivity(null);
      return undefined;
    }
    if (onStoragePage) {
      setActivity(readStorageMigrationActivity());
      const handleActivity = () => {
        if (getAuthToken() === session) setActivity(readStorageMigrationActivity());
      };
      window.addEventListener(STORAGE_MIGRATION_ACTIVITY_EVENT, handleActivity);
      return () => window.removeEventListener(STORAGE_MIGRATION_ACTIVITY_EVENT, handleActivity);
    }
    setActivity(null);
    return watchMigrationActivity({
      win: window, doc: document, current: captureAuthSession(), update: setActivity,
      read: async (signal) => {
        const result = await apiFetch("/storage/migration/operations/active", { signal, cache: "no-store" });
        return storageMigrationActivitySnapshot(result);
      },
    });
  }, [enabled, onStoragePage, session]);

  if (!enabled) return null;
  const status = String(activity?.status || "unknown");
  const completedBytes = Number(activity?.completedBytes);
  const currentBytes = Number(activity?.currentItemBytes);
  const totalBytes = Number(activity?.totalBytes);
  const percent = Number.isFinite(completedBytes) && Number.isFinite(totalBytes) && totalBytes > 0
    ? Math.min(99, Math.max(0, Math.floor(((completedBytes + (Number.isFinite(currentBytes) ? currentBytes : 0)) / totalBytes) * 100)))
    : null;
  const statusKey = status === "queued"
    ? "nav.migrationQueued"
    : status === "cancel_requested"
      ? "nav.migrationCancelRequested"
      : status === "building"
        ? "nav.migrationPreparing"
        : "nav.migrationRunning";
  const operationId = activity?.operationId;
  const href = operationId ? `/storage?migration=${encodeURIComponent(operationId)}` : "/storage";

  return (
    <span className={`migrationNavIndicatorSlot ${activity ? "isActive" : ""}`} aria-hidden={activity ? undefined : "true"}>
      {activity ? (
        <Link className="migrationNavIndicator" href={href} title={t("nav.migrationOpen")} aria-label={`${t(statusKey)}${percent === null ? "" : `, ${percent}%`}`}>
          <img src="/assets/icons/ui/storage.png" alt="" />
          <span>{t(statusKey)}</span>
          {percent !== null ? <strong>{percent}%</strong> : <i aria-hidden="true" />}
        </Link>
      ) : null}
    </span>
  );
}

export default function Layout({ children, className = "" }) {
  const pathname = usePathname();
  const router = useRouter();
  const { currentUser, status: currentUserStatus } = useCurrentUser();
  const { t } = useI18n();
  const [logoutBusy, setLogoutBusy] = useState(false);
  const [logoutError, setLogoutError] = useState(null);
  const [logoutConfirmOpen, setLogoutConfirmOpen] = useState(false);

  useEffect(() => {
    fetch("/api/system/status")
      .then((response) => response.ok ? response.json() : null)
      .then((status) => {
        if (status?.setup_required) {
          router.replace("/setup");
          return;
        }
        if (status?.language) {
          const normalized = normalizeLocale(status.language);
          persistLocale(normalized);
        }
        if (!getAuthToken()) {
          router.replace("/login");
        }
      })
      .catch(() => {
        if (!getAuthToken()) router.replace("/login");
      });
  }, [router]);

  const [logoutRecovery, setLogoutRecovery] = useState(null);
  useEffect(() => {
    if (!logoutRecovery) return;
    let active = true, pending = false, tries = 0, timer;
    const controller = new AbortController();
    async function verify() {
      if (!active || pending || !logoutRecovery.current()) return;
      pending = true;
      try {
        const signal = AbortSignal.any && AbortSignal.timeout
          ? AbortSignal.any([controller.signal, AbortSignal.timeout(8000)]) : controller.signal;
        const user = await apiFetch("/auth/me", { signal });
        if (!active || !logoutRecovery.current() || !user?.id) return;
        setLogoutRecovery(null);
        window.dispatchEvent(new CustomEvent("km-vms-live-session-confirmed"));
      } catch {
        if (!active) return;
        if (!getAuthToken()) router.replace("/login");
        else if (logoutRecovery.current() && ++tries <= 3) timer = setTimeout(verify, tries * 2000);
      } finally { pending = false; }
    }
    void verify();
    window.addEventListener("online", verify);
    window.addEventListener("focus", verify);
    return () => {
      active = false;
      clearTimeout(timer);
      controller.abort();
      window.removeEventListener("online", verify);
      window.removeEventListener("focus", verify);
    };
  }, [logoutRecovery, router]);

  async function logout() {
    if (logoutBusy) return;
    const current = captureAuthSession();
    setLogoutRecovery(null);
    setLogoutBusy(true);
    try {
      if (!await logoutAuthSession()) return;
      localStorage.removeItem("vms_login_redirect");
      sessionStorage.removeItem("vms_login_redirect");
      router.push("/login");
    } catch (error) {
      if (current()) setLogoutRecovery({ current });
      setLogoutError({ id: `logout-${Date.now()}`, title: t("common.logout"), message: error?.message, tone: "error" });
    } finally { setLogoutBusy(false); }
  }

  const visibleItems = currentUser ? items.filter((item) => canAccessPath(currentUser, item.href)) : [];
  const canOpenStorage = currentUser ? canAccessPath(currentUser, "/storage") : false;
  const canOpenSettings = currentUser ? canAccessPath(currentUser, "/settings") : false;
  const canOpenRecording = currentUser ? canAccessPath(currentUser, "/ai-recording") : false;

  useEffect(() => {
    if (pathname === "/login" || pathname === "/setup") return;
    if (!getAuthToken() || currentUserStatus === "no_token" || currentUserStatus === "denied") {
      router.replace("/login");
      return;
    }
    if (!currentUser) return;
    if (pathname !== "/" && !canAccessPath(currentUser, pathname)) {
      router.replace("/live");
    }
  }, [currentUser, currentUserStatus, pathname, router]);

  return (
    <div className={className ? `layoutShell ${className}` : "layoutShell"}>
      <OperationToast toast={logoutError} onClose={() => setLogoutError(null)} />
      <OperationDialog dialog={logoutConfirmOpen ? {
        id: "logout-confirm", title: t("sessionActions.title"), message: t("sessionActions.message"),
        tone: "neutral", presentation: "compact-confirmation", busy: logoutBusy,
        closeLabel: t("sessionActions.cancel"), cancelLabel: t("sessionActions.cancel"), confirmLabel: t("sessionActions.confirm"),
        onConfirm: logout,
      } : null} onClose={() => setLogoutConfirmOpen(false)} />
      <header className="topNav">
        <div className="topNavInner">
          <Link href="/" className="topBrand" aria-label="KM VMS">
            <span>KM</span>
            <span>VMS</span>
          </Link>

          <nav className="topNavItems">
            {visibleItems.map((item) => (
              <Link
                key={item.href}
                href={item.href}
                className={`topNavItem ${pathname === item.href ? "active" : ""}`}
                title={t(item.labelKey)}
                aria-label={t(item.labelKey)}
              >
                {item.iconSrc ? <img className="topNavIconImage" src={item.iconSrc} alt="" /> : <span className="topNavGlyph">{item.glyph}</span>}
              </Link>
            ))}
          </nav>

          <div className="topNavRight">
            <MigrationActivityIndicator enabled={Boolean(currentUser && canOpenStorage)} onStoragePage={pathname === "/storage"} t={t} />
            <CameraEventsHub currentUser={currentUser} />
            <SystemHealthIndicator
              currentUser={currentUser}
              pathname={pathname}
            />
            {canOpenRecording ? (
              <Link href="/ai-recording"
                className={`topNavItem ${pathname === "/ai-recording" ? "active" : ""}`}
                aria-label={t("aiRecording.title")} title={t("aiRecording.title")}>
                <img className="topNavIconImage" src="/assets/icons/dashboard/ai-recording-v2.png" alt="" />
              </Link>
            ) : null}
            {canOpenStorage ? (
              <Link
                href="/storage"
                className={`topNavItem ${pathname === "/storage" ? "active" : ""}`}
                title={t("nav.storage")}
                aria-label={t("nav.storage")}
              >
                <img className="topNavIconImage" src="/assets/icons/ui/storage.png" alt="" />
              </Link>
            ) : null}

            {canOpenSettings ? (
              <Link
                href="/settings"
                className={`topNavItem ${pathname === "/settings" ? "active" : ""}`}
                title={t("nav.settings")}
                aria-label={t("nav.settings")}
              >
                <img className="topNavIconImage" src="/assets/icons/ui/settings.png" alt="" />
              </Link>
            ) : null}

            <button
              className="topNavItem topNavButton"
              onClick={() => setLogoutConfirmOpen(true)}
              disabled={logoutBusy}
              type="button"
              title={t("common.logout")}
              aria-label={t("common.logout")}
            >
              <img className="topNavIconImage" src="/assets/icons/ui/logout.png" alt="" />
            </button>
          </div>
        </div>
      </header>

      <main className="mainContent">{children}</main>
    </div>
  );
}
