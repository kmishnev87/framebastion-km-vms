"use client";

import { useId, useMemo, useRef, useState } from "react";
import { archiveExportInstant } from "../lib/archiveExports";
import { archiveEndManual, archiveEndWallText, archiveEndWindows, availableArchiveEndDays, nearestArchiveEnd } from "../lib/archiveExportEnd";
import { productInstantInputValue } from "../lib/timezone";
import { DateTimeTrigger, ProductDateTimePopup } from "./ProductDateTimePicker";

export default function ArchiveExportEndField({ start, end, max, zone, locale, disabled, copy, descriptionId,
  invalid, containerRef, headerRef, onCommit, onPending }) {
  const id = useId();
  const [popup, setPopup] = useState(null);
  const [typed, setTyped] = useState(null);
  const edit = useRef(null);
  const trigger = useRef(null), root = useRef(null);
  const windows = useMemo(() => archiveEndWindows(start, max, zone), [start, max, zone]);
  const days = useMemo(() => availableArchiveEndDays(windows), [windows]);
  const local = Number.isFinite(end) ? productInstantInputValue(new Date(end), zone) : "";
  const scope = [start, max, zone].join("|");
  const open = popup && popup.scope === scope && !disabled && days.length > 0;
  const disabledField = disabled || !days.length;
  const labels = { prev: copy.endPrevMonth, next: copy.endNextMonth, hour: copy.endHour, minute: copy.endMinute,
    second: copy.endSecond, apply: copy.endApply, cancel: copy.cancel };

  function close(restoreFocus = false) {
    setPopup(null);
    if (restoreFocus) trigger.current?.focus({ preventScroll: true });
  }
  function commitTyped() {
    const draft = edit.current;
    if (!draft || draft.scope !== scope || !draft.pending) return;
    const result = archiveEndManual(draft.text, days[0], windows, max, value => archiveExportInstant(value, zone));
    const keep = result.state === "invalid" || result.state === "tooEarly";
    edit.current = keep ? { ...draft, pending: false } : null;
    setTyped(edit.current); onPending(false); onCommit(result);
  }
  function toggle() {
    if (open) { close(); return; }
    const wall = local ? Date.parse(local + "Z") : windows[0].first;
    // Keep the actual occurrence if this wall time exists twice and the
    // operator opens the calendar without changing the selection.
    const exact = windows.some(window => wall >= window.first && wall <= window.last && wall - window.offset === end);
    const choice = exact ? { wall, instant: end } : nearestArchiveEnd(windows, -Infinity, Infinity, wall);
    if (choice) setPopup({ choice, scope });
  }
  return <>
    <div className="archiveExportField" data-clip-picker-open={open ? "true" : undefined}
      onKeyDown={event => {
        if (event.key === "Escape" && open) { event.preventDefault(); event.stopPropagation(); close(true); }
      }}>
      <label htmlFor={id}>{copy.end}</label>
      <div className="productDateTimeField archiveClipEndInput" ref={root}>
        <input id={id} className="input" type="text" autoComplete="off" spellCheck={false} maxLength={24}
          data-archive-end-input aria-describedby={descriptionId} aria-invalid={invalid || undefined}
          placeholder={copy.endPlaceholder}
          value={typed?.scope === scope ? typed.text : archiveEndWallText(local)} disabled={disabledField}
          onChange={event => {
            edit.current = { text: event.target.value, scope, pending: true };
            setTyped(edit.current); onPending(true);
          }} onBlur={commitTyped}
          onKeyDown={event => { if (event.key === "Enter") { event.preventDefault(); commitTyped(); } }}/>
        <DateTimeTrigger mode="datetime" triggerRef={trigger} label={copy.endCalendar} open={open}
          controls={id + "-calendar"} disabled={disabledField} data-archive-end-calendar onClick={toggle}/>
      </div>
    </div>
    {open && <ProductDateTimePopup key={scope} id={id + "-calendar"} mode="datetime" locale={locale}
      label={copy.endCalendar} labels={labels} anchorRef={root} portalRef={containerRef} headerRef={headerRef}
      initial={popup.choice} windows={windows} testingPrefix="archive-end" close={close} commit={choice => {
        edit.current = null; setTyped(null); onPending(false); onCommit({ state: "selected", instant: choice.instant }); close(true);
      }}/>}
  </>;
}
