import { readI18nSource } from "./helpers/readI18nSources.mjs";
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = dirname(fileURLToPath(import.meta.url));
const root = resolve(__dirname, "..");

function read(path) {
  return fs.readFileSync(resolve(root, path), "utf8");
}

function readEffectiveCss(path) {
  const content = read(path);
  const imports = [...content.matchAll(/@import\s+"\.\/([^"]+)";/g)];
  if (!imports.length) return content;
  return imports.map((match) => read(`app/${match[1]}`)).join("\n");
}

function exists(path) {
  return fs.existsSync(resolve(root, path));
}

const home = read("app/page.js");
const layout = read("components/Layout.js");
const indicator = read("components/SystemHealthIndicator.js");
const systemStatus = read("app/system-status/page.js");
const apk = read("app/apk/page.js");
const api = read("lib/api.js");
const routePermissions = read("lib/routePermissions.js");
const i18n = readI18nSource();
const css = readEffectiveCss("app/globals.css");

const metaSource = systemStatus.slice(systemStatus.indexOf("function domainMeta("), systemStatus.indexOf("function problemCountLabel("));
const metaContext = {};
vm.runInNewContext(`${metaSource}\nthis.meta = domainMeta;`, metaContext);
const translate = (key, params) => `${key}:${params?.count ?? ""}`;
const liveRow = { domain: "live", severity: "ok", problem_count: 0 };
assert.equal(metaContext.meta(liveRow, translate, { active_streams_count: 3 }), "systemStatus.activeLive:3");
assert.equal(metaContext.meta(liveRow, translate, { active_streams_count: 1 }), "systemStatus.activeLive:1");
assert.equal(metaContext.meta(liveRow, translate, { active_streams_count: 0 }), "systemStatus.neutralLive:");
for (const value of [undefined, null, NaN, -1]) {
  assert.equal(metaContext.meta(liveRow, translate, { active_streams_count: value }), "systemStatus.loading:");
}
assert.equal(metaContext.meta({ ...liveRow, severity: "unknown" }, translate, { active_streams_count: 0 }), "systemStatus.loading:");
assert.equal(metaContext.meta({ ...liveRow, severity: "error", problem_count: 1 }, translate, { active_streams_count: 0 }), "systemStatus.incidentCount:1");
assert.equal(metaContext.meta({ ...liveRow, severity: "error", problem_count: 2, affected_count: 1 }, translate), "systemStatus.affectedCameras:1");
assert.equal(metaContext.meta({ domain: "cameras", severity: "error", problem_count: 2, affected_count: 1 }, translate), "systemStatus.affectedCameras:1");
assert.equal(metaContext.meta({ domain: "reconciliation", severity: "warning", problem_count: 1, affected_count: 7 }, translate), "systemStatus.affected:7");
assert.equal(metaContext.meta({ ...liveRow, domain: "storage" }, translate), "systemStatus.domainOk:");
assert.match(systemStatus, /domainMeta\(row, t, systemHealth\.runtimeStatus\?\.domains\?\.live\?\.summary\)/);
assert.match(systemStatus, /useSystemHealthStatus\(currentUser, \{ overview: false \}\)/);
assert.match(indicator, /problemLimit: overview \? undefined : Infinity/);

for (const asset of [
  "public/assets/icons/dashboard/system-status-base.png",
  "public/assets/icons/dashboard/system-status-alert.png",
  "public/assets/backgrounds/dashboard-cards/system-status.svg",
  "public/assets/icons/ui/system-status-base.png",
  "public/assets/icons/ui/system-status-alert.png",
  "public/assets/icons/ui/diagnostics.svg",
  "public/assets/icons/dashboard/apk.png",
  "public/assets/backgrounds/dashboard-cards/apk.svg",
  "public/assets/backgrounds/dashboard-cards/storage.svg",
]) {
  assert.equal(exists(asset), true, `${asset} missing`);
}

assert.equal(home.includes("OperatorProblemBanners"), false);
assert.equal(home.includes('href: "/system-status"'), false);
assert.equal(home.includes('href: "/ai-recording"'), true);
assert.equal(home.includes('href: "/apk"'), false);
assert.equal(home.includes("dashboard-cards/ai-recording.svg"), true);
assert.equal(home.includes("dashboard-cards/apk.svg"), false);
assert.equal(home.includes("dashboard-cards/storage.svg"), true);
assert.equal(home.includes("dashboard-cards/settings.svg"), true);
assert.equal(home.includes('href: "/storage"'), true);

const dashboardOrder = [
  'href: "/cameras"',
  'href: "/recordings"',
  'href: "/live"',
  'href: "/chronology"',
  'href: "/storage"',
  'href: "/ai-recording"',
  'href: "/?camera_events=1"',
  'href: "/settings"',
].map((needle) => home.indexOf(needle));
assert.equal(dashboardOrder.every((index) => index >= 0), true);
assert.deepEqual([...dashboardOrder].sort((a, b) => a - b), dashboardOrder);

assert.equal(layout.includes("LanguageSelect"), false);
assert.equal(layout.includes("topLanguageSelect"), false);
assert.equal(layout.includes("topUserChip"), false);
assert.equal(layout.includes("username"), false);
assert.equal(layout.includes('href="/storage"'), true);
assert.equal(layout.includes("<SystemHealthIndicator"), true);
assert.equal(indicator.includes('href="/system-status"'), true);
assert.equal(layout.includes('href="/ai-recording"'), true);
assert.equal(layout.indexOf("<SystemHealthIndicator") < layout.indexOf('href="/storage"'), true);
assert.equal(layout.indexOf('href="/storage"') < layout.indexOf('href="/settings"'), true);
assert.equal(layout.indexOf('href="/settings"') < layout.indexOf("topNavButton"), true);

assert.equal(indicator.includes("getSystemRuntimeStatus({ force, overview })"), true);
assert.equal(indicator.includes("userCanReadRuntimeStatus(currentUser)"), true);
assert.equal(indicator.includes("setInterval(loadStatus, REFRESH_MS)"), true);
assert.equal(indicator.includes("system-status-base.png"), true);
assert.equal(indicator.includes("system-status-alert.png"), true);
assert.equal(css.includes("@keyframes systemHealthPulse"), false);
assert.equal(css.includes(".systemHealthNavItem.attention"), true);

assert.equal(api.includes("canUserAccessRoute(user, href)"), true);
assert.equal(routePermissions.includes('"/system-status"'), true);
assert.equal(routePermissions.includes('permission: "run_diagnostics"'), true);
assert.equal(routePermissions.includes('"/apk"'), true);
assert.equal(routePermissions.includes("placeholderOnly: false"), true);

assert.equal(systemStatus.includes('apiFetch("/system/runtime/status")'), false);
assert.equal(systemStatus.includes("useSystemHealthStatus"), true);
assert.equal(systemStatus.includes("systemStatusPanel"), true);
assert.equal(systemStatus.includes("systemStatusRail"), true);
assert.equal(systemStatus.includes("systemStatusDetail"), true);
assert.equal(systemStatus.includes("systemStatus.safeHint"), true);
assert.equal(systemStatus.includes("rtsp://"), false);
assert.equal(systemStatus.includes("Authorization"), false);

assert.equal(apk.includes("Mobile Client PRO"), false);
assert.equal(apk.includes("fetchAndroidRelease"), true);
assert.equal(apk.includes("href=\"/\""), true);
assert.equal(apk.includes("androidDownload.instructions"), true);

for (const key of [
  "nav.systemHealth",
  "dashboard.systemHealthTitle",
  "dashboard.apkTitle",
  "systemStatus.title",
  "systemStatus.forbidden",
  "apkPage.title",
]) {
  const parts = key.split(".");
  assert.equal(i18n.includes(`${parts.at(-1)}:`), true, `${key} missing`);
}

assert.equal(i18n.includes("Состояние системы"), true);
assert.equal(i18n.includes("System Health"), true);
assert.equal(i18n.includes("系统状态"), true);
assert.equal(i18n.includes("Скачать APK"), true);
assert.equal(i18n.includes("Download APK"), true);
assert.equal(i18n.includes("下载 APK"), true);

for (const forbidden of [
  "/system/update/apply",
  "/system/migrations/apply",
  "/system/restore/apply",
  "/system/db-adoption/apply",
  "apk.zip",
  "application/vnd.android.package-archive",
  "download=",
]) {
  assert.equal(`${home}\n${layout}\n${systemStatus}\n${apk}`.includes(forbidden), false, `${forbidden} should be absent`);
}
