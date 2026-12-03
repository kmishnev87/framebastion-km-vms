"use client";

import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useI18n } from "../lib/i18n";
import { productInstantInputValue } from "../lib/timezone";
import { PICKER_DAY, PICKER_HOUR, PICKER_MINUTE, PICKER_SECOND, movePickerMonth, nearestPickerChoice,
  padPickerNumber, parsePickerField, pickerDay, pickerFieldText, pickerMonthCells,
  pickerOffset, pickerValueAt, pickerValueWall, pickerWall } from "../lib/productDateTimePicker";

const LABELS = {
  ru: { date: "Выбрать дату", datetime: "Выбрать дату и время", time: "Выбрать время", prev: "Предыдущий месяц",
    next: "Следующий месяц", hour: "Часы", minute: "Минуты", second: "Секунды", clear: "Очистить", close: "Закрыть", cancel: "Отмена", apply: "Применить" },
  en: { date: "Choose date", datetime: "Choose date and time", time: "Choose time", prev: "Previous month",
    next: "Next month", hour: "Hours", minute: "Minutes", second: "Seconds", clear: "Clear", close: "Close", cancel: "Cancel", apply: "Apply" },
  "zh-CN": { date: "选择日期", datetime: "选择日期和时间", time: "选择时间", prev: "上个月",
    next: "下个月", hour: "小时", minute: "分钟", second: "秒", clear: "清除", close: "关闭", cancel: "取消", apply: "应用" },
};

const pickerCopy = locale => LABELS[locale] || LABELS.en;

export function DateTimeTrigger({ mode, triggerRef, label, open, controls, onClick, ...rest }) {
  return <button ref={triggerRef} type="button" className="productDateTimeTrigger" aria-label={label} title={label}
    aria-haspopup="dialog" aria-expanded={Boolean(open)} aria-controls={open ? controls : undefined}
    onClick={onClick} {...rest}>
    {mode === "time"
      ? <svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="5.5"/><path d="M8 5v3l2 1"/></svg>
      : <svg viewBox="0 0 16 16" aria-hidden="true">
        <rect x="2.5" y="3.5" width="11" height="10" rx="1.5"/><path d="M5 2.5v3m6-3v3M3 7h10m-7 3h4"/>
      </svg>}
  </button>;
}

export function ProductDateTimePopup({ mode, seconds = mode === "datetime", locale, labels: override, label, id,
  anchorRef, portalRef, headerRef, initial, windows, commit, close, clear, validate, dateOnPick,
  testingPrefix }) {
  const [choice, setChoice] = useState(initial);
  const [month, setMonth] = useState(() => pickerWall(initial.wall).slice(0, 7));
  const layer = useRef(null), panel = useRef(null), shade = useRef(null);
  const currentClose = useRef(close);
  currentClose.current = close;
  // Keep the popup in its owner (dialog, feed or fullscreen), but position it against the viewport.
  const host = portalRef?.current || anchorRef.current?.closest('[role="dialog"][aria-modal="true"]')
    || document.fullscreenElement || document.body;
  const labels = override || pickerCopy(locale);

  useLayoutEffect(() => {
    const box = panel.current, anchor = anchorRef.current, surface = layer.current;
    if (!box || !anchor || !surface) return;
    const place = () => {
      // The fixed layer excludes the browser's reserved scrollbar gutter, even when innerWidth includes it.
      const frame = surface.getBoundingClientRect();
      const viewport = window.visualViewport;
      const leftEdge = viewport?.offsetLeft ?? 0, topEdge = viewport?.offsetTop ?? 0;
      const view = { left: Math.max(frame.left, leftEdge), top: Math.max(frame.top, topEdge),
        right: Math.min(frame.right, leftEdge + (viewport?.width ?? window.innerWidth)),
        bottom: Math.min(frame.bottom, topEdge + (viewport?.height ?? window.innerHeight)) };
      box.style.maxWidth = Math.max(0, view.right - view.left - 16) + "px";
      box.style.maxHeight = Math.max(0, view.bottom - view.top - 16) + "px";
      // On a narrow clip form, don't float over its header and remaining fields as if they were usable.
      const minAbove = view.right - view.left <= 560 ? headerRef?.current?.getBoundingClientRect().bottom : undefined;
      const { left, top, placement } = pickerOffset(anchor.getBoundingClientRect(), view, box.getBoundingClientRect(), minAbove);
      box.style.left = (left - frame.left) + "px";
      box.style.top = (top - frame.top) + "px";
      box.dataset.placement = placement;
      if (placement === "detached") box.setAttribute("aria-modal", "true");
      else box.removeAttribute("aria-modal");
    };
    const resize = new ResizeObserver(place);
    [box, anchor, surface, host, headerRef?.current].filter(Boolean).forEach(node => resize.observe(node));
    window.addEventListener("scroll", place, true);
    window.addEventListener("resize", place);
    window.visualViewport?.addEventListener("resize", place);
    window.visualViewport?.addEventListener("scroll", place);
    place();
    box.focus({ preventScroll: true });
    return () => {
      resize.disconnect(); window.removeEventListener("scroll", place, true); window.removeEventListener("resize", place);
      window.visualViewport?.removeEventListener("resize", place);
      window.visualViewport?.removeEventListener("scroll", place);
    };
  }, [anchorRef, headerRef, host]);

  useEffect(() => {
    const outside = event => {
      if (shade.current === event.target) { event.preventDefault(); currentClose.current(true); return; }
      if (!anchorRef.current?.contains(event.target) && !panel.current?.contains(event.target)) currentClose.current(false);
    };
    const fullscreen = () => currentClose.current(false);
    document.addEventListener("pointerdown", outside, true);
    document.addEventListener("focusin", outside);
    document.addEventListener("fullscreenchange", fullscreen);
    return () => {
      document.removeEventListener("pointerdown", outside, true);
      document.removeEventListener("focusin", outside);
      document.removeEventListener("fullscreenchange", fullscreen);
    };
  }, [anchorRef]);

  const day = pickerWall(choice.wall).slice(0, 10), base = pickerDay(choice.wall);
  const h = Math.floor((choice.wall - base) / PICKER_HOUR);
  const m = Math.floor((choice.wall - base) / PICKER_MINUTE) % 60;
  const s = Math.floor((choice.wall - base) / PICKER_SECOND) % 60;
  const valid = value => validChoice(value.wall);
  const validChoice = wall => !validate || validate(pickerValueAt(wall, mode, seconds));
  const intersects = (first, last) => !windows || windows.some(window => window.first <= last && window.last >= first);
  const firstOf = value => Date.parse(value + "-01T00:00:00Z");
  function canNav(value) {
    if (!value) return false;
    const after = movePickerMonth(value, 1);
    return intersects(firstOf(value), after ? firstOf(after) - PICKER_SECOND : Infinity);
  }
  function choose(anchor, unit, preferred, apply = false) {
    const selected = nearestPickerChoice(windows, anchor, anchor + unit - PICKER_SECOND, preferred);
    if (!selected) return;
    if (apply && valid(selected)) commit(selected);
    else { setChoice(selected); setMonth(pickerWall(selected.wall).slice(0, 7)); }
  }
  const [prev, next] = [movePickerMonth(month, -1), movePickerMonth(month, 1)];
  const weekdays = new Intl.DateTimeFormat(locale, { weekday: "short", timeZone: "UTC" });
  const values = [
    [labels.hour, "hour", 24, h, PICKER_HOUR, base, m * PICKER_MINUTE + s * PICKER_SECOND],
    [labels.minute, "minute", 60, m, PICKER_MINUTE, base + h * PICKER_HOUR, s * PICKER_SECOND],
    [labels.second, "second", 60, s, PICKER_SECOND, base + h * PICKER_HOUR + m * PICKER_MINUTE, 0],
  ];
  function onKeyDown(event) {
    if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); close(true); return; }
    if (event.key !== "Tab") return;
    event.stopPropagation();
    const controls = panel.current.querySelectorAll("button:enabled, select:enabled");
    const first = controls[0], last = controls[controls.length - 1], active = document.activeElement;
    if (active === panel.current || active === (event.shiftKey ? first : last)) {
      event.preventDefault();
      (event.shiftKey ? last : first)?.focus();
    }
  }
  return createPortal(<div ref={layer} className="productDateTimeLayer">
  <div ref={panel} id={id} role="dialog" tabIndex={-1} aria-label={label}
    className={"productDateTimePopup" + (testingPrefix ? " archiveClipEndPopup" : "")}
    data-product-picker={mode} data-clip-picker-open="true" onKeyDown={onKeyDown}>
    {mode !== "time" && <>
      <div className="productDateTimeMonth">
        <button type="button" aria-label={labels.prev} disabled={!canNav(prev)} onClick={() => setMonth(prev)}>‹</button>
        <span aria-live="polite">{new Intl.DateTimeFormat(locale, { month: "long", year: "numeric", timeZone: "UTC" }).format(new Date(firstOf(month)))}</span>
        <button type="button" aria-label={labels.next} disabled={!canNav(next)} onClick={() => setMonth(next)}>›</button>
      </div>
      <div className="productDateTimeDays">
        {Array.from({ length: 7 }, (_, index) => <span className="productDateTimeWeekday" key={index}>
          {weekdays.format(new Date(Date.UTC(2026, 0, 5 + index)))}</span>)}
        {pickerMonthCells(month).map((value, index) => {
          if (!value) return <span key={index} aria-hidden="true"/>;
          const first = pickerValueWall(value, "date");
          return <button type="button" key={index} disabled={!intersects(first, first + PICKER_DAY - PICKER_SECOND)}
            aria-pressed={day === value} aria-label={value} data-picker-day={value}
            data-archive-end-day={testingPrefix ? value : undefined}
            onClick={() => choose(first, PICKER_DAY, first + choice.wall - base, dateOnPick)}>{Number(value.slice(8))}</button>;
        })}
      </div>
    </>}
    {mode !== "date" && <div className={"productDateTimeClock" + (seconds ? "" : " hasMinutes")}>
      {values.slice(0, seconds ? 3 : 2).map(([fieldLabel, name, count, value, unit, anchor, remainder]) => <label key={name}>
        <span>{fieldLabel}</span>
        <select className="productDateTimeClockSelect" value={value} data-picker-clock={name}
          data-archive-end-clock={testingPrefix ? name : undefined} onChange={event => {
            const first = anchor + Number(event.target.value) * unit;
            choose(first, unit, first + remainder);
          }}>
          {Array.from({ length: count }, (_, index) => {
            const first = anchor + index * unit;
            return <option key={index} value={index} disabled={!intersects(first, first + unit - PICKER_SECOND)}>{padPickerNumber(index)}</option>;
          })}
        </select>
      </label>)}
    </div>}
    <div className="productDateTimeActions">
      {clear && <button type="button" className="productDateTimeAction isClear" onClick={clear}>{labels.clear}</button>}
      <button type="button" className="productDateTimeAction" onClick={() => close(true)}>{dateOnPick ? labels.close : labels.cancel}</button>
      {!dateOnPick && <button type="button" className="productDateTimeAction isApply" disabled={!valid(choice)} onClick={() => commit(choice)}>{labels.apply}</button>}
    </div>
  </div>
  <div ref={shade} className="productDateTimeShade" aria-hidden="true"/>
  </div>, host);
}

export default function ProductDateTimeField({ mode = "date", seconds = mode === "datetime", value, label, zone = "UTC", shortYear,
  disabled, allowEmpty, min, max, onChange, onEnter, onValidity, validate, portalRef, headerRef, className = "",
  inputClassName = "input", fieldId, dateOnPick = mode === "date", onPending, ...inputProps }) {
  const id = useId();
  const { locale } = useI18n();
  const labels = pickerCopy(locale);
  const accessibleLabel = label || labels[mode];
  const [initial, setInitial] = useState(null);
  const [draft, setDraft] = useState(null);
  const inputDraft = useRef(null);
  const field = useRef(null), trigger = useRef(null);
  const limits = min || max ? [{ first: min ? pickerValueWall(min, mode) : -Infinity,
    last: max ? pickerValueWall(max, mode) + (mode === "date" ? PICKER_DAY - PICKER_SECOND : 0) : Infinity, offset: 0 }] : undefined;
  const visibleDraft = draft?.base === value ? draft : null;

  function close(focus) {
    setInitial(null);
    if (focus) trigger.current?.focus({ preventScroll: true });
  }
  function isValid(next) {
    return typeof next === "string" && (next ? (!min || next >= min) && (!max || next <= max) && (!validate || validate(next)) : allowEmpty);
  }
  function publish(next) {
    inputDraft.current = null; setDraft(null);
    onValidity?.(true); onPending?.(false);
    if (next !== value) onChange(next);
  }
  function commitTyped() {
    const buffer = inputDraft.current;
    if (!buffer || buffer.base !== value) return { valid: true, edited: false };
    const next = parsePickerField(buffer.text, mode, value?.slice(0, 10), seconds);
    if (!isValid(next)) {
      const invalid = { ...buffer, invalid: true };
      inputDraft.current = invalid; setDraft(invalid); onValidity?.(false); onPending?.(false);
      return { valid: false, edited: true };
    }
    publish(next);
    return { valid: true, edited: true, next };
  }
  function toggle() {
    if (initial) return close(false);
    const fallback = productInstantInputValue(new Date(), zone);
    const fallbackForMode = mode === "date" ? fallback.slice(0, 10) : mode === "time" ? (seconds ? "00:00:00" : "00:00") : fallback;
    const wall = pickerValueWall(value || fallbackForMode, mode);
    if (!Number.isFinite(wall)) return;
    setInitial(nearestPickerChoice(limits, -Infinity, Infinity, wall));
  }
  const open = initial && !disabled;
  return <>
    <div className={"productDateTimeField " + className} ref={field} data-minute-field={mode === "time" && !seconds ? "true" : undefined}
      data-clip-picker-open={open ? "true" : undefined}
      onKeyDown={event => {
        if (event.key === "Escape" && open) { event.preventDefault(); event.stopPropagation(); close(true); }
      }}>
      <input {...inputProps} id={fieldId} aria-label={accessibleLabel} type="text" autoComplete="off" spellCheck={false}
        className={inputClassName} maxLength={24} disabled={disabled}
        aria-invalid={visibleDraft?.invalid || undefined} value={visibleDraft?.text ?? pickerFieldText(value, mode, shortYear)}
        onChange={event => {
          inputDraft.current = { text: event.target.value, base: value };
          setDraft(inputDraft.current); onValidity?.(true); onPending?.(true);
        }} onBlur={commitTyped} onKeyDown={event => {
          if (event.key !== "Enter") return;
          event.preventDefault();
          const result = commitTyped(); if (result.valid) onEnter?.(result);
        }}/>
      <DateTimeTrigger triggerRef={trigger} mode={mode} label={labels[mode]} open={open} controls={id}
        disabled={disabled} onClick={toggle}/>
    </div>
    {open && <ProductDateTimePopup id={id} mode={mode} seconds={seconds} locale={locale} label={labels[mode]}
      anchorRef={field} portalRef={portalRef} headerRef={headerRef}
      initial={initial} windows={limits} validate={isValid} dateOnPick={dateOnPick} close={close}
      clear={allowEmpty && value ? () => { publish(""); close(true); } : null}
      commit={choice => { publish(pickerValueAt(choice.wall, mode, seconds)); close(true); }}/>}
  </>;
}
