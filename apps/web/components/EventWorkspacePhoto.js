"use client";

import { useEffect, useRef, useState } from "react";
import { apiFetchBlob, captureAuthSession } from "../lib/api";
import { useAuthSession } from "../lib/useAuthSession";

const LIMIT = 48;
let owner = null;
const photos = new Map();

export function EventFeedIcon({ name }) {
  const marks = {
    feed:<><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M14 4v16M17 8h1M17 12h1M17 16h1M6.5 8h4M6.5 12h4M6.5 16h4"/></>,
    date:<><rect x="3" y="5" width="18" height="16" rx="2"/><path d="M7 3v4m10-4v4M3 10h18m-12 5h2m3 0h2"/></>,
    camera:<><rect x="3" y="6" width="13" height="12" rx="2"/><path d="m16 10 5-3v10l-5-3"/></>,
    filter:<path d="M4 5h16l-6 7v5l-4 2v-7z"/>,
    close:<path d="m6 6 12 12M18 6 6 18"/>,
    collapse:<><path d="M3 12h12m-5-5 5 5-5 5M20 5v14"/></>,
    expand:<><path d="M15 12H3m5-5-5 5 5 5M20 5v14"/></>,
    zoom:<><circle cx="10.5" cy="10.5" r="6"/><path d="m15 15 5 5m-12-9.5h5m-2.5-2.5v5"/></>,
    reset:<path d="M3 11a9 9 0 1 1 2.6 6.4M3 5v6h6"/>,
    check:<path d="m5 12 4 4L19 6"/>,
    play:<path d="m9 5 11 7-11 7z"/>,
    list:<><path d="M9 6h11M9 12h11M9 18h11M4 6h1M4 12h1M4 18h1"/></>,
    photo:<><rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="8.5" cy="9" r="1.5"/><path d="m3 17 5-4 3 2 3.5-4L21 17"/></>,
  };
  return <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.65"
    strokeLinecap="round" strokeLinejoin="round">{marks[name]}</svg>;
}

export function EventFeedButton({ icon, label, pressed, onClick, className = "", disabled = false, ...props }) {
  return <button type="button" className={"eventFeedIconButton " + className}
    title={label} aria-label={label} aria-pressed={pressed} onClick={onClick}
    onDoubleClick={event => event.stopPropagation()} disabled={disabled} {...props}>
    <EventFeedIcon name={icon}/>
  </button>;
}

export function useEventPhoto(id, active) {
  const session = useAuthSession();
  const [photo, setPhoto] = useState(null);
  useEffect(() => {
    if (owner !== session) { owner = session; photos.clear(); }
    if (!id || !session || !active) return;
    const current = captureAuthSession(), abort = new AbortController();
    let url;
    function publish(blob) {
      if (abort.signal.aborted || !current()) return;
      url = URL.createObjectURL(blob);
      setPhoto({ id, session, url });
    }
    if (photos.has(id)) {
      const blob = photos.get(id);
      photos.delete(id); photos.set(id, blob);
      if (blob) publish(blob);
    } else {
      apiFetchBlob("/camera-events/" + encodeURIComponent(id) + "/snapshot", { signal: abort.signal })
        .then(({ blob }) => {
          if (abort.signal.aborted || !current() || !blob?.size || blob.size > 2 * 1024 * 1024) return;
          photos.set(id, blob);
          if (photos.size > LIMIT) photos.delete(photos.keys().next().value);
          publish(blob);
        }).catch(() => {});
    }
    return () => {
      abort.abort();
      if (url) URL.revokeObjectURL(url);
      setPhoto(previous => previous?.url === url ? null : previous);
    };
  }, [id, active, session]);
  return active && photo?.id === id && photo.session === session ? photo.url : "";
}

export default function EventWorkspacePhoto({ event, label, eager = false }) {
  const holder = useRef(null);
  const [seen, setSeen] = useState(false);
  useEffect(() => {
    if (eager || !holder.current) return;
    if (typeof IntersectionObserver === "undefined") { setSeen(true); return; }
    const observer = new IntersectionObserver(entries => setSeen(entries[0]?.isIntersecting === true), { rootMargin: "48px" });
    observer.observe(holder.current);
    return () => observer.disconnect();
  }, [eager]);
  const url = useEventPhoto(event?.snapshot_available !== false ? event?.id : null, eager || seen);
  return <span ref={holder} className="eventFeedPhoto" data-event-photo={url ? "ready" : "empty"}>
    {url ? <img src={url} alt={label} loading={eager ? undefined : "lazy"}/> : <EventFeedIcon name="photo"/>}
  </span>;
}
