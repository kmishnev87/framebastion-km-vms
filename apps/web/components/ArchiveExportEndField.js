"use client";

import { useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { archiveExportInstant } from "../lib/archiveExports";
import { archiveEndManual, archiveEndWallText, archiveEndWindows, availableArchiveEndDays, nearestArchiveEnd } from "../lib/archiveExportEnd";
import { productInstantInputValue } from "../lib/timezone";

const HOUR = 3600000, MINUTE = 60000, SECOND = 1000, DAY = 24 * HOUR;
const pad = value => String(value).padStart(2, "0");
const clock = moment => new Date(moment).toISOString();
const atDay = date => Date.parse(`${date}T00:00:00Z`);

function ArchiveEndCalendar({ popup, setPopup, days, windows, locale, copy, panelRef, onClose, onApply, id }) {
  const { month, choice } = popup;
  const day = clock(choice.wall).slice(0, 10);
  const base = atDay(day);
  const h = Math.floor((choice.wall - base) / HOUR);
  const m = Math.floor((choice.wall - base) / MINUTE) % 60;
  const s = Math.floor((choice.wall - base) / SECOND) % 60;
  const monthStart = new Date(`${month}-01T00:00:00Z`);
  const weekdayOffset = (monthStart.getUTCDay() + 6) % 7;
  const nextMonth = new Date(monthStart.getTime());
  nextMonth.setUTCMonth(monthStart.getUTCMonth() + 1);
  const monthLength = (nextMonth.getTime() - monthStart.getTime()) / DAY;
  const months = [...new Set(days.map(value => value.slice(0, 7)))];
  const monthIndex = months.indexOf(month);
  const monthLabel = new Intl.DateTimeFormat(locale, { month: "long", year: "numeric", timeZone: "UTC" }).format(monthStart);
  const weekdayLabels = new Intl.DateTimeFormat(locale, { weekday: "short", timeZone: "UTC" });
  const intersects = (first, last) => windows.some(window => window.first <= last && window.last >= first);

  function choose(anchor, unit, preferred) {
    const selected = nearestArchiveEnd(windows, anchor, anchor + unit - SECOND, preferred);
    if (selected) setPopup({ choice: selected, month: clock(selected.wall).slice(0, 7) });
  }

  return <div ref={panelRef} className="archiveClipEndPopup" id={id} role="dialog" aria-label={copy.endCalendar}
    data-clip-picker-open="true" tabIndex={-1}
    onKeyDown={event => {
      if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); onClose(); }
    }}>
    <div className="archiveClipEndMonth">
      <button type="button" className="archiveClipEndNav" aria-label={copy.endPrevMonth} disabled={monthIndex <= 0}
        onClick={() => setPopup({ choice, month: months[monthIndex - 1] })}>‹</button>
      <span>{monthLabel}</span>
      <button type="button" className="archiveClipEndNav" aria-label={copy.endNextMonth} disabled={monthIndex === months.length - 1}
        onClick={() => setPopup({ choice, month: months[monthIndex + 1] })}>›</button>
    </div>
    <div className="archiveClipEndDays">
      {Array.from({ length: 7 }, (_, index) => <span className="archiveClipEndWeekday" key={index}>
        {weekdayLabels.format(new Date(Date.UTC(2026, 0, 5 + index)))}</span>)}
      {Array.from({ length: weekdayOffset }, (_, index) => <span key={`pad${index}`} aria-hidden="true" />)}
      {Array.from({ length: monthLength }, (_, index) => {
        const thisDay = `${month}-${pad(index + 1)}`;
        const start = atDay(thisDay);
        return <button type="button" key={thisDay} disabled={!days.includes(thisDay)} aria-pressed={day === thisDay}
          aria-label={thisDay} data-archive-end-day={thisDay}
          onClick={() => choose(start, DAY, start + choice.wall - base)}>{index + 1}</button>;
      })}
    </div>
    <div className="archiveClipEndTime">
      {[
        [copy.endHour, "hour", 24, h, HOUR, base, m * MINUTE + s * SECOND],
        [copy.endMinute, "minute", 60, m, MINUTE, base + h * HOUR, s * SECOND],
        [copy.endSecond, "second", 60, s, SECOND, base + h * HOUR + m * MINUTE, 0],
      ].map(([label, name, count, value, unit, anchor, remainder]) => <label key={name}>
        <span>{label}</span>
        <select className="select" value={value} data-archive-end-clock={name} onChange={event => {
          const first = anchor + Number(event.target.value) * unit;
          choose(first, unit, first + remainder);
        }}>
          {Array.from({ length: count }, (_, index) => {
            const first = anchor + index * unit;
            return <option key={index} value={index} disabled={!intersects(first, first + unit - SECOND)}>{pad(index)}</option>;
          })}
        </select>
      </label>)}
    </div>
    <div className="archiveClipEndActions">
      <button type="button" className="button secondary" onClick={onClose}>{copy.cancel}</button>
      <button type="button" className="button primary" onClick={() => onApply(choice.instant)}>{copy.endApply}</button>
    </div>
  </div>;
}

export default function ArchiveExportEndField({ start, end, max, zone, locale, disabled, copy, descriptionId,
  invalid, containerRef, onCommit, onPending }) {
  const id = useId();
  const [popup, setPopup] = useState(null);
  const [typed, setTyped] = useState(null);
  const edit = useRef(null);
  const trigger = useRef(null), panel = useRef(null), root = useRef(null);
  const windows = useMemo(() => archiveEndWindows(start, max, zone), [start, max, zone]);
  const days = useMemo(() => availableArchiveEndDays(windows), [windows]);
  const local = Number.isFinite(end) ? productInstantInputValue(new Date(end), zone) : "";
  const scope = `${start}|${max}|${zone}`;
  const open = popup && popup.scope === scope && !disabled && days.length > 0;
  const disabledField = disabled || !days.length;

  function close(restoreFocus = false) {
    setPopup(null);
    if (restoreFocus) trigger.current?.focus({ preventScroll: true });
  }

  useLayoutEffect(() => {
    if (!open) return;
    const host = containerRef.current, box = panel.current, button = trigger.current;
    if (!host || !box || !button) return;
    const place = () => {
      const bounds = host.getBoundingClientRect(), anchor = button.getBoundingClientRect();
      const field = root.current.getBoundingClientRect(), menu = box.getBoundingClientRect();
      const x = Math.max(8, Math.min(field.left - bounds.left, bounds.width - menu.width - 8));
      const above = anchor.top - bounds.top - menu.height - 4;
      const below = anchor.bottom - bounds.top + 4;
      const y = Math.max(8, Math.min(below + menu.height <= bounds.height - 8 || above < 8 ? below : above,
        bounds.height - menu.height - 8));
      box.style.insetInlineStart = `${x}px`;
      box.style.top = `${y}px`;
    };
    const observer = new ResizeObserver(place);
    [host, box, button].forEach(node => observer.observe(node));
    window.addEventListener("scroll", place, true);
    place();
    box.focus({ preventScroll: true });
    return () => { observer.disconnect(); window.removeEventListener("scroll", place, true); };
  }, [open, containerRef]);

  useEffect(() => {
    if (!open) return;
    const outside = event => {
      if (!root.current?.contains(event.target) && !panel.current?.contains(event.target)) setPopup(null);
    };
    document.addEventListener("pointerdown", outside, true);
    document.addEventListener("focusin", outside);
    return () => { document.removeEventListener("pointerdown", outside, true); document.removeEventListener("focusin", outside); };
  }, [open]);

  function commitTyped() {
    const draft = edit.current;
    if (!draft || draft.scope !== scope || !draft.pending) return;
    const result = archiveEndManual(draft.text, days[0], windows, max, value => archiveExportInstant(value, zone));
    const keep = result.state === "invalid" || result.state === "tooEarly";
    edit.current = keep ? { ...draft, pending: false } : null;
    setTyped(edit.current);
    onPending(false);
    onCommit(result);
  }

  function toggle() {
    if (open) { close(); return; }
    const wall = local ? Date.parse(`${local}Z`) : windows[0].first;
    const choice = nearestArchiveEnd(windows, -Infinity, Infinity, wall);
    if (choice) setPopup({ choice, month: clock(choice.wall).slice(0, 7), scope });
  }

  return <>
    <div className="archiveExportField archiveClipEndField" ref={root} data-clip-picker-open={open ? "true" : undefined}
      onKeyDown={event => {
        if (event.key === "Escape" && open) { event.preventDefault(); event.stopPropagation(); close(true); }
      }}>
      <label htmlFor={id}>{copy.end}</label>
      <div className="archiveClipEndInput">
        <input id={id} className="input" type="text" autoComplete="off" spellCheck={false} maxLength={24}
          data-archive-end-input aria-describedby={descriptionId} aria-invalid={invalid || undefined}
          placeholder={copy.endPlaceholder}
          value={typed?.scope === scope ? typed.text : archiveEndWallText(local)} disabled={disabledField}
          onChange={event => {
            edit.current = { text: event.target.value, scope, pending: true };
            setTyped(edit.current);
            onPending(true);
          }}
          onBlur={commitTyped}
          onKeyDown={event => { if (event.key === "Enter") { event.preventDefault(); commitTyped(); } }} />
        <button ref={trigger} type="button" aria-label={copy.endCalendar} title={copy.endCalendar} disabled={disabledField}
          aria-haspopup="dialog" aria-expanded={Boolean(open)} aria-controls={open ? `${id}-calendar` : undefined}
          data-archive-end-calendar onClick={toggle}>
          <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" aria-hidden="true">
            <rect x="2.5" y="3.5" width="11" height="10" rx="1.5" /><path d="M5 2.5v3m6-3v3M3 7h10m-7 3h4" />
          </svg>
        </button>
      </div>
    </div>
    {open && containerRef.current && createPortal(<ArchiveEndCalendar popup={popup} setPopup={next => setPopup({ ...next, scope })}
      days={days} windows={windows} locale={locale} copy={copy} panelRef={panel} id={`${id}-calendar`}
      onClose={() => close(true)} onApply={instant => {
        edit.current = null; setTyped(null); onPending(false); onCommit({ state: "selected", instant }); close(true);
      }} />, containerRef.current)}
  </>;
}
