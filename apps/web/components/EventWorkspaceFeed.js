"use client";

import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { apiFetch, captureAuthSession } from "../lib/api";
import { eventErrorKey, CAMERA_EVENT_REFRESH } from "../lib/cameraEvents";
import { eventFeedCameraGroups, eventFeedQuery, eventWorkspaceCopy, formatEventFeedTimestamp, mergeFeedRows, EVENT_FEED_KINDS } from "../lib/eventWorkspace";
import { useAuthSession } from "../lib/useAuthSession";
import { useI18n } from "../lib/i18n";
import EventWorkspacePhoto, { EventFeedButton } from "./EventWorkspacePhoto";
import { OperationToast } from "./OperationFeedback";
import ProductDateTimeField from "./ProductDateTimePicker";

const EMPTY = { from:"", to:"", camera:"", kind:"", source:"" };
const CLOSED = { next:null, through:null, timezone:"UTC" };

export function useEventFeedView(open) {
  const [photos, setPhotos] = useState(false);
  useEffect(() => {
    try { if (open) setPhotos(localStorage.getItem("km-vms-event-feed-view") === "photos"); } catch (_) {}
  }, [open]);
  function choose(value) {
    setPhotos(value);
    try { localStorage.setItem("km-vms-event-feed-view", value ? "photos" : "list"); } catch (_) {}
  }
  return [photos, choose];
}

export function EventFeedViewToggle({ photos, choose }) {
  const { locale } = useI18n();
  const l = eventWorkspaceCopy(locale);
  return <div className="eventFeedViewToggle" role="group" aria-label={l.feed}>
    <EventFeedButton icon="list" label={l.compact} pressed={!photos} onClick={()=>choose(false)}/>
    <EventFeedButton icon="photo" label={l.photos} pressed={photos} onClick={()=>choose(true)}/>
  </div>;
}

export function EventFeedTrigger({ open, onClick, className = "" }) {
  const { locale } = useI18n();
  const l = eventWorkspaceCopy(locale);
  return <EventFeedButton icon="feed" className={className} label={open ? l.collapse : l.feed} pressed={open}
    onClick={onClick} data-event-feed-toggle="true"/>;
}

export function markEventFeedOpened(event) {
  const current = captureAuthSession();
  if (event.read || !current()) return;
  apiFetch("/camera-events/read", { method:"POST", headers:{"Content-Type":"application/json"},
    body:JSON.stringify({ids:[event.id]}) }).then(() => {
    if (current()) window.dispatchEvent(new Event(CAMERA_EVENT_REFRESH));
  }).catch(()=>{});
}

export default function EventWorkspaceFeed({
  view, onViewChange, mode, cameras = [], shownCameraIds = [], modalHostRef, fullscreenRootRef, onTarget
}) {
  const { t, locale } = useI18n();
  const l = eventWorkspaceCopy(locale);
  const session = useAuthSession();
  const visible = view !== "closed";
  const expanded = view === "expanded";
  const [host, setHost] = useState(null);
  const [filters, setFilters] = useState(EMPTY);
  const [draft, setDraft] = useState(EMPTY);
  const [menu, setMenu] = useState(null);
  const [revision, setRevision] = useState(0);
  const [rows, setRows] = useState([]);
  const [windowInfo, setWindowInfo] = useState(CLOSED);
  const [fetching, setFetching] = useState(false);
  const [listFailed, setListFailed] = useState(false);
  const [toast, setToast] = useState(null);
  const [selection, setSelection] = useState(null);
  const [photo, setPhoto] = useState(null);
  const requestRef = useRef(null), targetRef = useRef(null);
  const targetGeneration = useRef(0);
  const listRef = useRef(null), scrollTop = useRef(0);
  const queryRef = useRef(null), panelRef = useRef(null), popoverRef = useRef(null), returnFocus = useRef(null);
  const expandedRef = useRef(expanded);
  const query = eventFeedQuery(filters, null, null, shownCameraIds);
  const ownsRows = Boolean(session && queryRef.current?.session === session);
  const choices = useMemo(() => eventFeedCameraGroups(cameras), [cameras]);

  useLayoutEffect(() => {
    if (!visible) return;
    function sync() {
      const fullscreen = document.fullscreenElement, root = fullscreenRootRef?.current;
      const inside = fullscreen && root && (fullscreen === root || root.contains(fullscreen) || fullscreen.contains(root));
      setHost(inside ? fullscreen : modalHostRef?.current || document.body);
    }
    function onFullscreenChange() {
      if (listRef.current?.clientHeight) scrollTop.current = listRef.current.scrollTop;
      sync();
    }
    sync(); document.addEventListener("fullscreenchange", onFullscreenChange);
    return () => document.removeEventListener("fullscreenchange", onFullscreenChange);
  }, [visible, modalHostRef, fullscreenRootRef]);

  useLayoutEffect(() => {
    if (listRef.current) listRef.current.scrollTop = scrollTop.current;
    if (returnFocus.current === view && panelRef.current) {
      panelRef.current.querySelector("[data-event-feed-disclosure]")?.focus({ preventScroll:true });
      returnFocus.current = null;
    }
  }, [view, host]);

  useLayoutEffect(() => {
    expandedRef.current = expanded;
  }, [expanded]);

  useLayoutEffect(() => {
    if (menu === "camera") panelRef.current?.querySelector('.eventFeedCameraChoices [aria-pressed="true"]')?.focus({ preventScroll:true });
  }, [menu]);

  useEffect(() => {
    if (!expanded || !menu || !host) return;
    function dismissOutside(event) {
      const target = event.target;
      if (popoverRef.current?.contains(target)) return;
      if (panelRef.current?.contains(target) && target instanceof Element && target.closest("[data-event-filter]")) return;
      setMenu(null);
    }
    function dismissKeyboardClick(event) {
      if (event.detail === 0) dismissOutside(event);
    }
    // Capture clicks inside the feed too: the portal stops bubbling to the player.
    document.addEventListener("pointerdown", dismissOutside, true);
    document.addEventListener("click", dismissKeyboardClick, true);
    return () => {
      document.removeEventListener("pointerdown", dismissOutside, true);
      document.removeEventListener("click", dismissKeyboardClick, true);
    };
  }, [expanded, menu, host]);

  function showError(error) {
    if (expandedRef.current) setToast({ title:t("cameraEvents.errors."+eventErrorKey(error)), tone:"warning" });
  }

  function load(reset = false) {
    if (!expanded || !session || (!reset && (requestRef.current || !windowInfo.next))) return;
    requestRef.current?.abort();
    const controller = new AbortController(), current = captureAuthSession();
    requestRef.current = controller;
    setFetching(true); setListFailed(false);
    apiFetch("/camera-events/feed?" + eventFeedQuery(filters, reset ? null : windowInfo.through,
      reset ? null : windowInfo.next, shownCameraIds), { signal:controller.signal })
      .then(page => {
        if (controller.signal.aborted || !current()) return;
        const items = Array.isArray(page.items) ? page.items : [];
        setRows(previous => mergeFeedRows(reset ? [] : previous, items));
        setWindowInfo({ next:page.next || null, through:page.through || null, timezone:page.timezone || "UTC" });
      }).catch(error => {
        if (!controller.signal.aborted && current()) { setListFailed(true); showError(error); }
      }).finally(() => {
        if (requestRef.current === controller) { requestRef.current = null; setFetching(false); }
      });
  }

  useEffect(() => {
    setMenu(null); setPhoto(null); setToast(null); setSelection(null);
    return () => {
      requestRef.current?.abort(); requestRef.current = null;
      targetRef.current?.abort(); targetGeneration.current++;
      queryRef.current = null;
    };
  }, [session]);

  useEffect(() => {
    if (expanded) return;
    setMenu(null); setPhoto(null); setToast(null);
  }, [expanded]);

  useEffect(() => {
    if (!expanded || !session) return;
    const loaded = queryRef.current;
    if (loaded?.session === session && loaded.query === query && loaded.revision === revision) return;
    queryRef.current = { session, query, revision };
    scrollTop.current = 0;
    if (listRef.current) listRef.current.scrollTop = 0;
    setRows([]); setWindowInfo(CLOSED); setToast(null); setSelection(null);
    load(true);
  }, [expanded, session, query, revision]);

  useEffect(() => {
    const element = listRef.current;
    if (!expanded || !ownsRows || !element || fetching || listFailed) return;
    if (windowInfo.next && element.scrollTop+element.clientHeight >= element.scrollHeight-180) load();
  }, [expanded, ownsRows, host, fetching, windowInfo, rows.length, listFailed]);

  if (!visible || !host) return null;
  function changeView(next) {
    if (listRef.current?.clientHeight) scrollTop.current = listRef.current.scrollTop;
    returnFocus.current = next === "closed" ? null : next;
    onViewChange(next);
  }
  if (!expanded) return createPortal(<div ref={panelRef} className="eventWorkspaceFeedTab"
    data-event-feed-collapsed={mode} onClick={event=>event.stopPropagation()} onPointerDown={event=>event.stopPropagation()}>
    <EventFeedButton icon="expand" label={l.expand} aria-expanded={false} data-event-feed-disclosure="expand"
      onClick={()=>changeView("expanded")}/>
  </div>, host);

  function change(key, value) {
    setFilters(previous => ({ ...previous, [key]:value }));
  }
  function switchMenu(which) {
    setDraft(filters);
    setMenu(previous => previous === which ? null : which);
  }
  function cameraOption(id, name) {
    return <button type="button" key={id} className="archiveCameraOption" aria-pressed={filters.camera === id}
      title={name} data-event-camera-option={id}
      onClick={()=>{
        change("camera",id); setMenu(null);
        panelRef.current?.querySelector('[data-event-filter="camera"]')?.focus({ preventScroll:true });
      }}><span>{name}</span></button>;
  }
  async function go(event) {
    if (!event.camera_id || event.source_ambiguous) return;
    setMenu(null);
    targetRef.current?.abort();
    const controller = new AbortController(), current = captureAuthSession();
    const generation = ++targetGeneration.current;
    const stillCurrent = () => generation === targetGeneration.current && !controller.signal.aborted && current();
    targetRef.current = controller; setSelection(event.id); setToast(null);
    try {
      const target = await apiFetch("/camera-events/" + encodeURIComponent(event.id) + "/workspace-target?mode=" + mode,
        { signal:controller.signal });
      if (!stillCurrent()) return;
      if (await onTarget(target, stillCurrent) !== false && stillCurrent()) {
        markEventFeedOpened(event);
      }
    } catch (error) {
      if (stillCurrent()) showError(error);
    } finally {
      if (targetRef.current === controller) targetRef.current = null;
    }
  }
  const filteredType = Boolean(filters.kind || filters.source);
  const dateInvalid = Boolean(draft.from && draft.to && draft.to < draft.from);
  return createPortal(<><aside ref={panelRef} className="eventWorkspaceFeed" data-event-feed={mode}
    aria-label={l.feed} onClick={event=>event.stopPropagation()} onPointerDown={event=>event.stopPropagation()}
    onKeyDown={event=>{ if (event.key === "Escape") { event.preventDefault(); event.stopPropagation();
      if (photo) setPhoto(null); else if (menu) setMenu(null); else changeView("collapsed"); } }}
    onDoubleClick={event=>event.stopPropagation()}>
    <div className="eventFeedHeader">
      <h2>{l.feed}</h2>
      <div className="eventFeedHeaderButtons">
        <EventFeedButton icon="date" label={l.day} pressed={Boolean(filters.from) || menu === "date"} aria-expanded={menu === "date"} onClick={()=>switchMenu("date")} data-event-filter="date"/>
        <EventFeedButton icon="camera" label={l.camera} pressed={Boolean(filters.camera) || menu === "camera"} aria-expanded={menu === "camera"} onClick={()=>switchMenu("camera")} data-event-filter="camera"/>
        <EventFeedButton icon="filter" label={l.filters} pressed={filteredType || menu === "type"} aria-expanded={menu === "type"} onClick={()=>switchMenu("type")} data-event-filter="type"/>
        <EventFeedButton icon="reset" label={l.refresh} disabled={fetching} onClick={()=>setRevision(value=>value+1)}/>
        <EventFeedButton icon="collapse" label={l.collapse} aria-expanded={true} data-event-feed-disclosure="collapse"
          onClick={()=>changeView("collapsed")}/>
        <EventFeedButton icon="close" label={l.close} onClick={()=>changeView("closed")} data-event-feed-close="true"/>
      </div>
    </div>
    {menu && <div ref={popoverRef} className="eventFeedPopover" data-event-filter-menu={menu}>
      {menu === "date" ? <>
        <div className="eventFeedDateFilter"><span>{l.from}</span>
          <ProductDateTimeField label={l.from} zone={windowInfo.timezone} value={draft.from} allowEmpty
            portalRef={popoverRef} onChange={from => setDraft(value => ({ ...value, from }))}/>
        </div>
        <div className="eventFeedDateFilter"><span>{l.to}</span>
          <ProductDateTimeField label={l.to} zone={windowInfo.timezone} value={draft.to} min={draft.from || undefined}
            allowEmpty portalRef={popoverRef} onChange={to => setDraft(value => ({ ...value, to }))}/>
        </div>
        {dateInvalid && <small role="alert">{l.invalid}</small>}
        <div className="eventFeedPopupActions">
          <EventFeedButton icon="reset" label={l.reset} onClick={()=>{
            setFilters(v=>({...v,from:"",to:""})); setMenu(null);
          }}/>
          <EventFeedButton icon="check" label={l.apply} disabled={!draft.from || dateInvalid} onClick={()=>{
            setFilters(v=>({...v,from:draft.from,to:draft.to})); setMenu(null);
          }}/>
        </div>
      </> : menu === "camera" ? <div className="eventFeedCameraChoices" role="group" aria-label={l.camera}>
        {cameraOption("", l.allCameras)}
        {mode === "chronology" && cameraOption("on-screen", l.onScreen)}
        {choices.active.map(camera=>cameraOption(camera.id,camera.name))}
        {choices.archived.length > 0 && <>
          <div className="archiveCameraDivider" role="separator" aria-label={t("chronologyArchive.retainedCameras")}>{t("chronologyArchive.retainedCameras")}</div>
          {choices.archived.map(camera=>cameraOption(camera.id,camera.name))}
        </>}
      </div> : <>
        <label>{l.kind}<select value={draft.kind} onChange={e=>setDraft(v=>({...v,kind:e.target.value}))}>
          <option value="">{l.anyKind}</option>
          {EVENT_FEED_KINDS.map(kind=><option key={kind} value={kind}>{t("cameraEvents.kinds."+kind)}</option>)}
        </select></label>
        <label>{l.source}<select value={draft.source} onChange={e=>setDraft(v=>({...v,source:e.target.value}))}>
          <option value="">{l.anySource}</option><option value="camera">{l.device}</option><option value="ai">{l.ai}</option>
        </select></label>
        <div className="eventFeedPopupActions">
          <EventFeedButton icon="reset" label={l.reset} onClick={()=>{setFilters(v=>({...v,kind:"",source:""}));setMenu(null);}}/>
          <EventFeedButton icon="check" label={l.apply} onClick={()=>{setFilters(v=>({...v,kind:draft.kind,source:draft.source}));setMenu(null);}}/>
        </div>
      </>}
    </div>}
    <div className="eventFeedScroll" ref={listRef} aria-busy={fetching} onScroll={e=>{
      const el=e.currentTarget;
      if (!el.clientHeight) return;
      scrollTop.current=el.scrollTop;
      if (ownsRows && !listFailed && windowInfo.next && el.scrollTop+el.clientHeight >= el.scrollHeight-300) load();
    }}>
      {ownsRows && !rows.length && !fetching && !listFailed && <div className="eventFeedEmpty"><strong>{l.empty}</strong>{l.filterHint}</div>}
      {ownsRows && rows.map(event => <article key={event.id} className={"eventFeedCard"+(selection===event.id?" active":"")}
        data-feed-event={event.id} onDoubleClick={()=>go(event)}>
        <div className="eventFeedCardFrame">
          <EventWorkspacePhoto event={event} label={event.snapshot_available ? l.photo : l.noPhoto}/>
          {event.snapshot_available && <EventFeedButton icon="zoom" className="eventFeedPhotoZoom" label={l.photo}
            onClick={()=>{setPhoto(event);markEventFeedOpened(event);}}/>}
        </div>
        <div className="eventFeedCaption">
          <time dateTime={event.occurred_at}>{formatEventFeedTimestamp(event.occurred_at, windowInfo.timezone, locale)}</time>
          <strong title={event.camera_name}>{event.camera_name}</strong>
          <EventFeedButton icon="play" label={l.go} className="eventFeedPlay" key={event.id}
            disabled={!event.camera_id || event.source_ambiguous} onClick={()=>go(event)}/>
        </div>
      </article>)}
      {(!ownsRows || fetching) && <div className="eventFeedEmpty" role="status">{l.loading}</div>}
    </div>
    {photo && <div className="eventFeedPhotoLayer" role="dialog" aria-label={l.photo}>
      <EventFeedButton icon="close" label={l.back} onClick={()=>setPhoto(null)}/>
      <EventWorkspacePhoto event={photo} label={l.photo} eager/>
    </div>}
  </aside>{ownsRows && <OperationToast toast={toast} onClose={()=>setToast(null)}/>}</>, host);
}
