const DOMAIN_PRIORITY = {
  storage: 0,
  recorder: 1,
  cameras: 2,
  live: 3,
  retention: 4,
  reconciliation: 5,
};

const SEVERITY_PRIORITY = {
  error: 0,
  warning: 1,
  info: 2,
  ok: 3,
  unknown: 4,
};

const MAX_BANNERS = 8;
const MAX_DRILLDOWN_ROWS = 6;
const RUNTIME_STATUS_PERMISSION = "run_diagnostics";
const RUNTIME_STATUS_DENIED_MESSAGES = new Set([
  "401",
  "403",
  "http 401",
  "http 403",
  "401 unauthorized",
  "403 forbidden",
  "forbidden",
  "not authenticated",
  "invalid token",
  "insufficient permissions",
  "permission denied",
  "section unavailable. user permissions are limited.",
  "права пользователя ограничены",
  "недостаточно прав",
  "недостаточно прав пользователя",
  "раздел недоступен. права пользователя ограничены.",
  "用户权限受限",
  "此部分不可用。用户权限受限。",
]);

export const DOMAIN_LABELS_RU = {
  cameras: "Камеры",
  live: "Онлайн",
  recorder: "Запись",
  storage: "Хранилище",
  retention: "Хранение",
  reconciliation: "Целостность архива",
};

const SEVERITY_LABELS_RU = {
  error: "Ошибка",
  warning: "Предупреждение",
  info: "Информация",
  ok: "Работает",
  unknown: "Нет данных",
};

const ACTIONS = {
  cameras: {
    href: "/cameras",
    label: "Открыть камеры",
    hint: "Проверьте настройки камер, сеть и параметры записи.",
  },
  live: {
    href: "/live",
    label: "Открыть онлайн",
    hint: "Проверьте активный онлайн-просмотр и доступность камеры.",
  },
  recorder: {
    href: "/diagnostics",
    label: "Открыть диагностику",
    hint: "Откройте диагностику и соберите архив только явным действием.",
  },
  storage: {
    href: "/storage",
    label: "Открыть хранилище",
    hint: "Проверьте настройки хранилища и доступность архива.",
  },
  retention: {
    href: "/storage",
    label: "Открыть хранение",
    hint: "Проверьте правила хранения и состояние обслуживания архива.",
  },
  reconciliation: {
    href: "/storage",
    label: "Открыть хранилище",
    hint: "Проверьте целостность архива через существующий раздел хранилища.",
  },
};

export function userCanReadRuntimeStatus(user) {
  return Array.isArray(user?.permissions) && user.permissions.includes(RUNTIME_STATUS_PERMISSION);
}

export function runtimeStatusUserIdentity(user) {
  if (!user) return null;
  const identity = user.id ?? user.username ?? user.role;
  if (identity != null) return String(identity);
  return userCanReadRuntimeStatus(user) ? "authorized-user" : null;
}

export function systemHealthIndicatorModel({
  user,
  summary = null,
  runtimeStatusKnown = false,
  permissionDenied = false,
} = {}) {
  const canRead = userCanReadRuntimeStatus(user);
  if (!canRead || permissionDenied) {
    return {
      visible: false,
      canRead,
      state: permissionDenied ? "denied" : "hidden",
      hasProblems: false,
    };
  }
  if (!runtimeStatusKnown || !summary) {
    return { visible: true, canRead: true, state: "unknown", hasProblems: false };
  }
  if (!["ok", "warning", "error"].includes(summary.severity)) {
    return { visible: true, canRead: true, state: "unknown", hasProblems: false };
  }
  const hasProblems = summary.severity !== "ok";
  return {
    visible: true,
    canRead: true,
    state: hasProblems ? "problem" : "healthy",
    hasProblems,
  };
}

export function isRuntimeStatusAccessDenied(error) {
  const rawStatus = error?.status ?? error?.response?.status;
  if (rawStatus !== undefined && rawStatus !== null && rawStatus !== "") {
    const status = Number(rawStatus);
    if (Number.isFinite(status)) return status === 401 || status === 403;
  }

  const message = String(error?.message || error || "")
    .toLowerCase()
    .replace(/\s+/g, " ")
    .trim();
  return RUNTIME_STATUS_DENIED_MESSAGES.has(message);
}

export function shouldStopRuntimeStatusPolling(error) {
  return isRuntimeStatusAccessDenied(error);
}

// Compare meaningful transitions, not every changing age/byte counter. The
// existing Cameras summary poll can invalidate warnings without a faster poll.
export function cameraRuntimeWarningKey(summary) {
  if (!summary) return null;
  const cameras = (summary.camera_recording_states || []).map((item) => [
    String(item.camera_id), item.enabled, item.job_state, item.current_failure,
    item.confirmed_recording, item.recording_health, item.stale_current_segment,
    item.heartbeat_current, item.recording_health_reason_codes || [],
    item.enabled && !item.confirmed_recording && item.recording_startup_elapsed_seconds != null
      && item.recording_startup_elapsed_seconds >= (item.recording_startup_warning_after_seconds || 30),
  ]).sort((left, right) => left[0].localeCompare(right[0]));
  return JSON.stringify([summary.health, summary.service_status, summary.heartbeat?.status, summary.heartbeat?.service_status, cameras]);
}

export function notifyCameraRuntimeChanged() {
  if (typeof window !== "undefined") window.dispatchEvent(new Event("kmvms:camera-runtime-changed"));
}

export function recordingFailureMessage(reason, reasons = [], state = "") {
  const codes = new Set([reason, ...reasons]);
  if (codes.has("auth_failed")) return "Камера отклонила логин или пароль.";
  if (codes.has("recorder_heartbeat_stale")) return "Сервис записи не подтверждает работу.";
  if (codes.has("camera_unreachable")) return "Нет связи с камерой.";
  if (codes.has("camera_archive_root_unavailable")) return "Папка записи камеры недоступна.";
  if (codes.has("camera_archive_root_read_only")) return "В папку камеры нельзя записывать.";
  if (codes.has("camera_archive_root_low_disk")) return "На диске с архивом камеры мало свободного места.";
  if (codes.has("recording_start_timeout")) return "Запись не началась за 30 секунд.";
  if (codes.has("recording_no_active_job")) return "Запись включена, но задача записи не запущена.";
  if (codes.has("recording_segment_not_rotating")) return "Файл записи не сменяется вовремя.";
  if (codes.has("recording_stale")) return "Не поступают новые видеоданные.";
  if (state === "restarting") return "Повторяем запуск записи после ошибки.";
  if (codes.has("recording_failed")) return "Ошибка записи. Проверьте подключение к камере.";
  return "Нет актуального подтверждения записи.";
}

function asArray(value) {
  return Array.isArray(value) ? value : [];
}

function asObject(value) {
  return value && typeof value === "object" && !Array.isArray(value) ? value : {};
}

function countFrom(value) {
  const number = Number(value || 0);
  return Number.isFinite(number) && number > 0 ? number : 0;
}

function domainLabel(domain) {
  return DOMAIN_LABELS_RU[domain] || "Система";
}

function severityLabel(severity) {
  return SEVERITY_LABELS_RU[severity] || SEVERITY_LABELS_RU.unknown;
}

function actionFor(domain) {
  return ACTIONS[domain] || null;
}

function pushBanner(items, banner) {
  if (!banner?.id || !banner?.domain || !banner?.severity) return;
  const action = actionFor(banner.domain);
  items.push({
    affected_count: 0,
    reason_codes: [],
    action_hint: action?.hint || "",
    action: action || null,
    domain_label: domainLabel(banner.domain),
    severity_label: severityLabel(banner.severity),
    ...banner,
  });
}

function sortAndBound(items, limit = MAX_BANNERS) {
  return items
    .sort((left, right) => {
      const severity = (SEVERITY_PRIORITY[left.severity] ?? 9) - (SEVERITY_PRIORITY[right.severity] ?? 9);
      if (severity) return severity;
      const domain = (DOMAIN_PRIORITY[left.domain] ?? 9) - (DOMAIN_PRIORITY[right.domain] ?? 9);
      if (domain) return domain;
      return String(left.id).localeCompare(String(right.id));
    })
    .slice(0, limit);
}

function storageWarnings(domain, items) {
  const reasons = asArray(domain.reason_codes);
  if (domain.severity === "ok") return;
  if (reasons.includes("storage_unavailable") || domain.available === false) {
    pushBanner(items, {
      id: "storage-unavailable",
      domain: "storage",
      severity: "error",
      title: "Хранилище недоступно",
      message: "Архив сейчас недоступен для записи или чтения.",
      reason_codes: reasons,
      action_hint: "Проверьте настройки хранилища и доступность папки архива.",
    });
    return;
  }
  if (reasons.includes("storage_unwritable") || domain.writable === false) {
    pushBanner(items, {
      id: "storage-unwritable",
      domain: "storage",
      severity: "error",
      title: "Хранилище недоступно для записи",
      message: "Новые записи могут не сохраняться в архив.",
      reason_codes: reasons,
      action_hint: "Проверьте права записи и свободное место.",
    });
  }
  if (reasons.includes("storage_unreadable") || domain.readable === false) {
    pushBanner(items, {
      id: "storage-unreadable",
      domain: "storage",
      severity: "warning",
      title: "Хранилище недоступно для чтения",
      message: "Просмотр архива может быть недоступен.",
      reason_codes: reasons,
      action_hint: "Проверьте подключение и права на папку архива.",
    });
  }
  if (reasons.includes("storage_low_space")) {
    pushBanner(items, {
      id: "storage-low-space",
      domain: "storage",
      severity: "warning",
      title: "Заканчивается место в архиве",
      message: "Свободное место ниже безопасного порога.",
      reason_codes: reasons,
      action_hint: "Проверьте правила хранения и настройки хранилища.",
    });
  }
  if (reasons.includes("storage_archive_root_unavailable")) {
    pushBanner(items, {
      id: "storage-archive-root-unavailable", domain: "storage", severity: "warning",
      title: "Часть архива недоступна", message: "Не удалось получить доступ к одному из расположений архива.",
      reason_codes: reasons, action_hint: "Откройте хранилище и проверьте подключение расположений архива.",
    });
  }
}

function recorderWarnings(domain, items) {
  const reasons = asArray(domain.safe_reason_codes || domain.reason_codes);
  if (domain.severity === "ok") return;
  if (reasons.includes("recorder_heartbeat_stale") || domain.severity === "error") {
    pushBanner(items, {
      id: "recorder-stale",
      domain: "recorder",
      severity: "error",
      title: "Сервис записи не подтверждает работу",
      message: "Сервис записи не прислал актуальный heartbeat или сообщил об ошибке.",
      reason_codes: reasons,
      action_hint: "Проверьте сервис записи и состояние текущих задач.",
    });
    return;
  }
  if (reasons.includes("recording_failed") || domain.severity === "warning") {
    pushBanner(items, {
      id: "recorder-warning",
      domain: "recorder",
      severity: "warning",
      title: "Запись работает с предупреждениями",
      message: "Часть записей может быть в состоянии retry или failed.",
      reason_codes: reasons,
      action_hint: "Проверьте состояние записи камер.",
    });
  }
}

function cameraWarnings(domain, items) {
  const storageCameras = asArray(domain.items).filter(item => item.archive_route);
  for (const blocked of [true, false]) {
    const affected = storageCameras.filter(item => (item.archive_route.status === "blocked") === blocked);
    if (!affected.length) continue;
    pushBanner(items, {
      id: blocked ? "camera-archive-blocked" : "camera-archive-failover", domain: "cameras",
      severity: blocked ? "error" : "warning",
      title: blocked ? "Камеры без доступной папки записи" : "Камеры переключены на другой том",
      message: blocked ? "Проверьте доступ к папкам и свободное место." : "Откройте хранилище, чтобы проверить исходный том.",
      affected_count: affected.length,
      affected_cameras: affected.map(item => ({ camera_id: item.camera_id, camera_name: item.name,
        reason: item.archive_route.reason, archive_route: item.archive_route, recording_state: item.recording_state })),
      reason_codes: affected.flatMap(item => asArray(item.reason_codes)),
      action_hint: "Откройте хранилище и проверьте подключение расположений архива.",
    });
  }
  const cameraItems = asArray(domain.items).filter((item) => {
    if (item.archive_route && (item.archive_route.status === "blocked" || item.severity !== "error")) return false;
    const reasons = asArray(item.reason_codes);
    if (reasons.includes("disabled") || reasons.includes("not_applicable")) return false;
    // Live has its own named warning. Do not relabel it as a recording failure.
    if (reasons.some((reason) => String(reason).startsWith("live_"))
      && !reasons.some((reason) => /^(recording_|recorder_)/.test(reason) || reason === "no_evidence")) return false;
    return ["warning", "error"].includes(item.severity);
  });
  const failed = cameraItems.filter((item) => item.severity === "error");
  const warning = cameraItems.filter((item) => item.severity === "warning");
  if (failed.length) {
    pushBanner(items, {
      id: "camera-recording-errors",
      domain: "cameras",
      severity: "error",
      title: "Есть камеры с ошибкой записи",
      message: `${failed.length} камер требуют проверки записи или доступности сети.`,
      affected_count: failed.length,
      affected_cameras: failed.map((item) => ({ camera_id: item.camera_id, camera_name: item.name,
        reason: item.last_safe_error_code, reason_codes: asArray(item.reason_codes), recording_state: item.recording_state })),
      reason_codes: Array.from(new Set(failed.flatMap((item) => asArray(item.reason_codes)))),
      action_hint: "Проверьте сеть камеры и состояние записи.",
    });
  }
  if (warning.length) {
    pushBanner(items, {
      id: "camera-recording-warnings",
      domain: "cameras",
      severity: "warning",
      title: "Есть предупреждения по записи камер",
      message: `${warning.length} камер без актуального подтверждения записи или со stale-сегментами.`,
      affected_count: warning.length,
      affected_cameras: warning.map((item) => ({ camera_id: item.camera_id, camera_name: item.name,
        reason: item.last_safe_error_code, reason_codes: asArray(item.reason_codes), recording_state: item.recording_state })),
      reason_codes: Array.from(new Set(warning.flatMap((item) => asArray(item.reason_codes)))),
      action_hint: "Проверьте режим записи и последние сегменты.",
    });
  }
}

function cameraSourceWarnings(domain, items) {
  for (const issue of asArray(domain.source_issues)) {
    if (!["ai", "camera"].includes(issue?.kind) || !Number.isSafeInteger(issue.camera_id) || issue.camera_id <= 0) continue;
    const cameras = asArray(issue.cameras);
    if (!cameras.length) continue;
    const ai = issue.kind === "ai";
    const unreachable = !ai && issue.cause === "unreachable";
    const cameraCount = cameras.filter((camera) => !camera.dependent).length;
    pushBanner(items, {
      id: unreachable ? "camera-source-unreachable" : `camera-source-${issue.kind}-${issue.camera_id}`,
      domain: "cameras", severity: "warning", affected_count: cameras.length,
      source_issue: issue,
      title: ai ? "AI не анализирует видео" : unreachable
        ? (cameraCount > 1 ? "Камеры недоступны" : "Камера недоступна")
        : issue.cause === "subscription" ? "Сбой приёма событий" : "Нет ответа по каналу событий",
      action: unreachable ? {
        href: cameraCount > 1 ? "/cameras" : `/cameras#camera-${issue.camera_id}`,
        label: cameraCount > 1 ? "Открыть камеры" : "Открыть камеру",
      } : { href: `/ai-recording#camera-${issue.camera_id}`, label: "Открыть AI и запись" },
    });
  }
}

function liveWarnings(domain, items) {
  const liveItems = asArray(domain.items).filter((item) => {
    const reasons = asArray(item.reason_codes);
    if (reasons.includes("not_applicable") || reasons.includes("not_requested")) return false;
    if (!item.running && !item.ready && item.state === "unknown" && reasons.includes("no_evidence")) return false;
    return ["warning", "error"].includes(item.severity);
  });
  const failed = liveItems.filter((item) => item.severity === "error");
  const starting = liveItems.filter((item) => item.severity === "warning");
  if (failed.length) {
    pushBanner(items, {
      id: "live-stream-errors",
      domain: "live",
      severity: "error",
      title: "Онлайн-поток недоступен",
      message: `${failed.length} активных онлайн-потоков завершились ошибкой или недоступны.`,
      affected_count: failed.length,
      affected_cameras: failed.map((item) => ({
        camera_id: item.camera_id, camera_name: item.camera_name,
        reason: item.safe_failure_reason, next_retry_at: item.next_retry_at,
      })),
      reason_codes: Array.from(new Set(failed.flatMap((item) => asArray(item.reason_codes)))),
      action_hint: "Проверьте онлайн-просмотр и доступность камеры.",
    });
  }
  if (starting.length) {
    pushBanner(items, {
      id: "live-stream-starting",
      domain: "live",
      severity: "warning",
      title: "Онлайн-поток долго запускается",
      message: `${starting.length} активных онлайн-потоков ещё не готовы к просмотру.`,
      affected_count: starting.length,
      affected_cameras: starting.map((item) => ({
        camera_id: item.camera_id, camera_name: item.camera_name,
        reason: item.safe_failure_reason, next_retry_at: item.next_retry_at,
      })),
      reason_codes: Array.from(new Set(starting.flatMap((item) => asArray(item.reason_codes)))),
      action_hint: "Проверьте онлайн-просмотр, если поток не появится.",
    });
  }
}

function retentionWarnings(domain, items) {
  const reasons = asArray(domain.reason_codes);
  if (domain.severity === "error" || reasons.includes("retention_failed")) {
    pushBanner(items, {
      id: "retention-failed",
      domain: "retention",
      severity: "error",
      title: "Обслуживание хранения завершилось ошибкой",
      message: "Автоматическое обслуживание архива не смогло завершиться штатно.",
      reason_codes: reasons,
      action_hint: "Проверьте правила хранения и состояние архива.",
    });
    return;
  }
  if (domain.severity === "warning" || reasons.includes("retention_completed_with_warnings") || reasons.includes("retention_policy_risk")) {
    pushBanner(items, {
      id: "retention-warning",
      domain: "retention",
      severity: "warning",
      title: "Хранение требует внимания",
      message: "Последний запуск обслуживания завершился с предупреждениями или политика требует проверки.",
      reason_codes: reasons,
      action_hint: "Проверьте правила хранения записей.",
    });
  }
}

function reconciliationWarnings(domain, items) {
  const reasons = asArray(domain.reason_codes);
  if (domain.severity === "ok") return;
  if (reasons.includes("reconciliation_problems_found")) {
    pushBanner(items, {
      id: "reconciliation-problems",
      domain: "reconciliation",
      severity: domain.path_outside_storage_count > 0 ? "error" : "warning",
      title: "Найдены проблемы целостности архива",
      message: "В архиве есть фрагменты, требующие разбора. Это не обязательно означает сбой текущей записи.",
      affected_count: countFrom(domain.problem_file_count),
      reason_codes: reasons,
      action_hint: "Откройте проверку архива: замечания можно перепроверить, исправить или разобрать группой.",
    });
  }
  if (reasons.includes("cleanup_candidates_present")) {
    pushBanner(items, {
      id: "reconciliation-cleanup",
      domain: "reconciliation",
      severity: "warning",
      title: "Есть кандидаты на очистку архива",
      message: "Найдены безопасные кандидаты для последующей проверки очистки.",
      affected_count: countFrom(domain.cleanup_candidate_count),
      reason_codes: reasons,
      action_hint: "Проверьте список проблем архива в соответствующем workflow.",
    });
  }
}

export function buildOperatorWarnings(runtimeStatus, options = {}) {
  const domains = asObject(runtimeStatus?.domains);
  const include = new Set(options.domains || Object.keys(DOMAIN_PRIORITY));
  const items = [];

  if (include.has("storage")) storageWarnings(asObject(domains.storage), items);
  if (include.has("recorder")) recorderWarnings(asObject(domains.recorder), items);
  if (include.has("cameras")) {
    cameraWarnings(asObject(domains.cameras), items);
    if (options.includeSourceIssues) cameraSourceWarnings(asObject(domains.cameras), items);
  }
  if (include.has("live")) liveWarnings(asObject(domains.live), items);
  if (include.has("retention")) retentionWarnings(asObject(domains.retention), items);
  if (include.has("reconciliation")) reconciliationWarnings(asObject(domains.reconciliation), items);

  // A newly introduced/degraded server state must not make the indicator red
  // with an empty explanation list, even if its reason is not mapped yet.
  for (const domainName of include) {
    const domain = asObject(domains[domainName]);
    if (domainName === "cameras" && !options.includeSourceIssues && asArray(domain.source_issues).length
        && !asArray(domain.items).some(item => ["warning", "error"].includes(item.severity))) continue;
    if (["warning", "error"].includes(domain.severity) && !items.some((item) => item.domain === domainName)) {
      pushBanner(items, { id: `${domainName}-status-unexplained`, domain: domainName, severity: domain.severity,
        title: "Раздел требует внимания", message: "Раздел сообщает о проблеме, но подробная причина не получена. Обновите состояние или откройте диагностику.",
        reason_codes: asArray(domain.reason_codes), action_hint: "Откройте соответствующий раздел для уточнения состояния." });
    }
  }

  return sortAndBound(items, options.limit || MAX_BANNERS);
}

function domainSeverity(domain) {
  const severity = String(asObject(domain).severity || "unknown");
  return severity in SEVERITY_PRIORITY ? severity : "unknown";
}

function isLiveDomainNeutral(domain) {
  const data = asObject(domain);
  const items = asArray(data.items);
  if (!items.length && ["ok", "unknown"].includes(domainSeverity(data))) return true;
  return items.every((item) => {
    const reasons = asArray(item.reason_codes);
    if (reasons.includes("not_applicable") || reasons.includes("not_requested")) return true;
    if (!item.running && !item.ready && item.state === "unknown" && reasons.includes("no_evidence")) return true;
    return item.severity === "ok";
  });
}

function effectiveDomainSeverity(domainName, domain) {
  if (domainName === "live" && isLiveDomainNeutral(domain)) return "ok";
  const severity = domainSeverity(domain);
  return severity === "info" ? "ok" : severity;
}

function isPendingIntegrityEvidence(domain) {
  const data = asObject(domain);
  const reasons = asArray(data.reason_codes);
  return data.severity === "unknown" && data.status === "no_evidence"
    && reasons.includes("no_evidence")
    && reasons.every((reason) => ["no_evidence", "reconciliation_unknown"].includes(reason))
    && !countFrom(data.problem_file_count) && !countFrom(data.cleanup_candidate_count)
    && !data.partial && !data.scan_limited;
}

function affectedCameraCount(incidents) {
  const ids = new Set();
  for (const incident of incidents) {
    // Recording and Live populate affected_cameras; source incidents have
    // their own list, including any linked cameras actually affected.
    for (const camera of [...asArray(incident.affected_cameras), ...asArray(incident.source_issue?.cameras)]) {
      const key = camera?.camera_id;
      const id = typeof key === "string" && /^\d+$/.test(key) ? Number(key) : key;
      if (Number.isSafeInteger(id) && id > 0) ids.add(id);
    }
  }
  return ids.size;
}

export function buildDashboardStatusSummary(runtimeStatus, options = {}) {
  const domains = asObject(runtimeStatus?.domains);
  // The compact card limit is presentation only. Counts use every active
  // incident, and a camera can appear in more than one incident.
  const warnings = buildOperatorWarnings(runtimeStatus, { includeSourceIssues: true, limit: Infinity });
  const detailLimit = Math.min(options.limit || Infinity, options.problemLimit || MAX_DRILLDOWN_ROWS);
  const rows = Object.keys(DOMAIN_PRIORITY).map((domainName) => {
    const domain = asObject(domains[domainName]);
    const severity = effectiveDomainSeverity(domainName, domain);
    const domainWarnings = warnings.filter((item) => item.domain === domainName);
    const affectedCount = domainName === "cameras" || domainName === "live"
      ? affectedCameraCount(domainWarnings)
      : domainWarnings.reduce((sum, item) => sum + countFrom(item.affected_count), 0);
    return {
      domain: domainName,
      label: domainLabel(domainName),
      severity,
      severity_label: severityLabel(severity),
      affected_count: affectedCount,
      problem_count: domainWarnings.length,
      action: actionFor(domainName),
    };
  });
  const problemRows = rows.filter((row) => ["error", "warning"].includes(row.severity) || row.problem_count > 0);
  const globalSeverity = warnings.some((item) => item.severity === "error") || problemRows.some((row) => row.severity === "error")
    ? "error"
    : warnings.some((item) => item.severity === "warning") || problemRows.some((row) => row.severity === "warning")
      ? "warning"
      : rows.some((row) => row.severity === "unknown"
        && !(row.domain === "reconciliation" && isPendingIntegrityEvidence(domains[row.domain]))) ? "unknown" : "ok";

  return {
    severity: globalSeverity,
    severity_label: severityLabel(globalSeverity),
    title: globalSeverity === "unknown" ? "Состояние системы уточняется" : globalSeverity === "ok" ? "Система работает штатно" : "Требуется внимание оператора",
    summary: globalSeverity === "ok"
      ? "Критичных предупреждений по камерам, записи, архиву и обслуживанию нет."
      : globalSeverity === "unknown" ? "По части служб пока нет достоверных данных."
        : "Проблемы сгруппированы по доменам без технических подробностей и секретов.",
    problem_count: warnings.length,
    affected_domains: problemRows.length,
    rows,
    problems: warnings.slice(0, detailLimit),
    diagnostics_hint: "Журнал и диагностический архив доступны в разделе «Настройки» при наличии прав.",
  };
}
