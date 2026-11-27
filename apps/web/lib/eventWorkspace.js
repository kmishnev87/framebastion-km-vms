import { CAMERA_EVENT_KINDS } from "./cameraEvents.js";
import { partitionArchiveCameras } from "./archiveCameraGroups.js";

export const EVENT_FEED_PAGE = 24;
export const EVENT_FEED_KINDS = [...CAMERA_EVENT_KINDS, "other"];
const DAY = /^\d{4}-\d{2}-\d{2}$/;
const EVENT_STAMP_SEPARATOR = "\u00a0\u00a0—\u00a0\u00a0";
const eventStampFormats = new Map();

export function formatEventFeedTimestamp(value, timezone = "UTC", locale = "ru-RU") {
  const instant = value instanceof Date ? value : new Date(value ?? NaN);
  if (!Number.isFinite(instant.getTime())) return "";
  const timeZone = timezone || "UTC";
  const key = JSON.stringify([locale, timeZone]);
  let format = eventStampFormats.get(key);
  if (!format) {
    const create = (language, zone) => ({
      clock: new Intl.DateTimeFormat(language, { timeZone: zone, hour: "2-digit", minute: "2-digit", hourCycle: "h23" }),
      date: new Intl.DateTimeFormat(language, { timeZone: zone, day: "2-digit", month: "2-digit", year: "numeric" }),
    });
    try {
      format = create(locale, timeZone);
    } catch {
      format = create("ru-RU", "UTC");
    }
    if (eventStampFormats.size >= 16) eventStampFormats.delete(eventStampFormats.keys().next().value);
    eventStampFormats.set(key, format);
  }
  return format.clock.format(instant) + EVENT_STAMP_SEPARATOR + format.date.format(instant);
}

export function workspaceEventDate(value) {
  // Keep milliseconds while representing the NAS's local calendar in the
  // timeline's synthetic UTC coordinates (not the browser's own timezone).
  return typeof value === "string" && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{3})?$/.test(value)
    ? new Date(value + "Z") : new Date(NaN);
}

export function eventRecordingItems(target) {
  const segments = target?.segments;
  if (!Array.isArray(segments) || !segments.length || !segments.every(item =>
    item?.segment_id && item.archive_root_id && item.recording_ref && Number.isFinite(item.offset_sec) && item.offset_sec >= 0)) return [];
  // The target route has already resolved these finalized, available files.
  // Keep the regular viewer actions (including download) on the same path.
  return segments.map(item => ({ ...item, availability_status:"available", available:true,
    playback_available:true, download_available:true }));
}

export function eventFeedQuery(filters, through, older, shownCameraIds = []) {
  const params = new URLSearchParams({ limit: String(EVENT_FEED_PAGE) });
  if (filters.camera && filters.camera !== "on-screen") params.set("camera_id", filters.camera);
  if (filters.camera === "on-screen") params.set("camera_ids", [...new Set(shownCameraIds.map(String))].sort().join(","));
  if (EVENT_FEED_KINDS.includes(filters.kind)) params.set("kind", filters.kind);
  if (filters.source === "camera" || filters.source === "ai") params.set("source", filters.source);
  if (DAY.test(filters.from || "")) {
    params.set("since", filters.from + "T00:00:00");
    params.set("until", (DAY.test(filters.to || "") ? filters.to : filters.from) + "T23:59:59.999999");
  }
  if (through) params.set("through", through);
  if (older) params.set("older", older);
  return String(params);
}

export function eventFeedCameraGroups(cameras) {
  const items = cameras.map(item => ({
    id: String(item.id ?? item.value ?? ""), name: item.name ?? item.label ?? "", deleted: item.deleted === true,
  })).filter(item => /^[1-9]\d*$/.test(item.id) && item.name);
  return partitionArchiveCameras(items);
}

export function mergeFeedRows(previous, page) {
  const rows = new Map(previous.map(item => [item.id, item]));
  for (const item of page) if (!rows.has(item.id)) rows.set(item.id, item);
  return [...rows.values()].sort((a, b) => Date.parse(b.occurred_at) - Date.parse(a.occurred_at)
    || String(b.id).localeCompare(String(a.id)));
}

export function clusterTimelineEvents(events, start, end, width, hitWidth = 15) {
  return clusterTimelineEventSlice(events.filter(event => event.ms >= start && event.ms <= end), end - start, width, hitWidth);
}

export function clusterTimelineEventSlice(events, span, width, hitWidth = 15) {
  const groups = [];
  if (!(span > 0)) return groups;
  const minGap = width > 0 ? hitWidth * span / width : 0;
  for (const event of events) {
    const last = groups.at(-1);
    if (last && event.ms - last.ms <= minGap) {
      last.events.push(event);
    } else {
      groups.push({ ms: event.ms, events: [event] });
    }
  }
  return groups;
}

const EN = { feed:"Event feed", close:"Close event feed", collapse:"Collapse event feed", expand:"Expand event feed", day:"Date or period", from:"From", to:"To (optional)",
  camera:"Filter by camera", allCameras:"All cameras", onScreen:"Cameras on screen", filters:"Filter by event",
  anyKind:"All event types", kind:"Event type", source:"Source", anySource:"Any source", device:"Camera", ai:"NAS AI",
  apply:"Apply", reset:"Clear filter", refresh:"Refresh event feed", photo:"Enlarge event photo", noPhoto:"No event photo",
  go:"Play event recording", compact:"Compact list", photos:"Photos", cluster:"Events", back:"Close photo",
  invalid:"The end date must not be before the start date.", empty:"No events for these filters.",
  filterHint:"Adjust the date, camera or event type.", loading:"Loading events…",
};
const RU = { feed:"Лента событий", close:"Закрыть ленту", collapse:"Свернуть ленту", expand:"Развернуть ленту", day:"Дата или период", from:"С даты", to:"По дату (необязательно)",
  camera:"Выбрать камеру", allCameras:"Все камеры", onScreen:"Камеры на экране", filters:"Фильтр событий",
  anyKind:"Все типы событий", kind:"Тип события", source:"Источник", anySource:"Любой источник", device:"Камера", ai:"AI на NAS",
  apply:"Применить", reset:"Сбросить фильтр", refresh:"Обновить ленту", photo:"Увеличить снимок события", noPhoto:"Снимка нет",
  go:"Открыть запись события", compact:"Компактный список", photos:"С фото", cluster:"Событий", back:"Закрыть снимок",
  invalid:"Конец периода не может быть раньше начала.", empty:"Нет событий по этим фильтрам.",
  filterHint:"Измени дату, камеру или тип события.", loading:"Загружаются события…",
};
const ZH = { feed:"事件列表", close:"关闭事件列表", collapse:"折叠事件列表", expand:"展开事件列表", day:"日期或时间范围", from:"开始日期", to:"结束日期（可选）",
  camera:"筛选摄像机", allCameras:"所有摄像机", onScreen:"屏幕上的摄像机", filters:"筛选事件",
  anyKind:"全部事件类型", kind:"事件类型", source:"来源", anySource:"所有来源", device:"摄像机", ai:"NAS AI",
  apply:"应用", reset:"重置筛选", refresh:"刷新事件列表", photo:"放大事件照片", noPhoto:"没有事件照片",
  go:"打开事件录像", compact:"紧凑列表", photos:"带照片", cluster:"个事件", back:"关闭照片",
  invalid:"结束日期不能早于开始日期。", empty:"没有符合筛选条件的事件。",
  filterHint:"更改日期、摄像机或事件类型。", loading:"正在加载事件…",
};
export const eventWorkspaceCopy = locale => String(locale).startsWith("ru") ? RU : String(locale).startsWith("zh") ? ZH : EN;
