"use client";

import { useEffect, useId, useRef } from "react";
import { RecordingUiIcon } from "./RecordingUiIcons";
import ProductDateTimeField from "./ProductDateTimePicker";
import { clockMinutes, clockText, MAX_SCHEDULE_WINDOWS, newWindow, weekBands, WEEK_DAYS } from "../lib/recordingSchedule.js";

export default function RecordingScheduleEditor({ draft, update, busy, problem, r, locale }) {
  const name = useId();
  const { windows, alerts } = draft.schedule;
  const windowList = useRef(null);
  const revealAdded = useRef(false);
  useEffect(() => {
    if (!revealAdded.current) return;
    revealAdded.current = false;
    const list = windowList.current;
    if (list) list.scrollTop = list.scrollHeight;
  }, [windows.length]);
  const bands = weekBands(draft.schedule);
  const short = new Intl.DateTimeFormat(locale, { weekday: "short", timeZone: "UTC" });
  const long = new Intl.DateTimeFormat(locale, { weekday: "long", timeZone: "UTC" });
  const dayName = (formatter, day) => formatter.format(new Date(Date.UTC(2024, 0, day)));
  const changeWindows = next => update({ ...draft, schedule: { ...draft.schedule, windows: next } });
  const replace = (index, delta) => changeWindows(windows.map((item,i) => i === index ? { ...item, ...delta } : item));
  const showError = Boolean(problem && problem !== "schedule_add_first");
  return <div className="recScheduleForm">
    <div className="recScheduleGuide">
      <p className="recScheduleCaption">{r("schedule_legend")}</p>
      {draft.source !== "none" && <div className="recScheduleAlerts" role="radiogroup" aria-label={r("schedule_alerts")}>
        <span aria-hidden="true">{r("schedule_alerts")}:</span>
        {["always","schedule"].map(mode => <label key={mode}>
          <input type="radio" name={name} checked={alerts === mode} disabled={busy}
            onChange={() => update({ ...draft, schedule: { ...draft.schedule, alerts: mode } })}/>
          {r("schedule_alerts_" + mode)}
        </label>)}
      </div>}
    </div>
    <div className="recScheduleWeek" role="group" aria-label={r("schedule_preview")}>
      <div className="recScheduleTicks"><span>00</span><span>06</span><span>12</span><span>18</span><span>24</span></div>
      {WEEK_DAYS.map((day,i) => <div className="recScheduleDay" key={day}>
        <span title={dayName(long, day)}>{dayName(short, day)}</span>
        <div className="recScheduleTrack" role="img"
          aria-label={dayName(long, day) + ": " + (bands[i].map(([from,to]) => clockText(from)+"–"+clockText(to)).join(", ") || r("schedule_no_recording"))}>
          {bands[i].map(([from,to]) => <i key={from} style={{ insetInlineStart: from/14.4+"%", width: (to-from)/14.4+"%" }} />)}
        </div>
      </div>)}
    </div>
    <button type="button" className="button secondary small recScheduleAdd" disabled={busy || windows.length >= MAX_SCHEDULE_WINDOWS}
      onClick={() => { revealAdded.current = true; changeWindows([...windows, newWindow()]); }}>+ {r("schedule_add")}</button>
    <div className="recScheduleWindows" ref={windowList}>
      {!windows.length && <p className="recScheduleCaption">{r("schedule_add_first")}</p>}
      {windows.map((item, index) => {
        const allDay = item.start === 0 && item.end === 0;
        return <fieldset key={index} disabled={busy} className="recScheduleWindow">
          <legend>{r("schedule_interval")} {index + 1}</legend>
          <div className="recScheduleWindowHead">
            <div className="recScheduleDays">
              {WEEK_DAYS.map(day => <button key={day} type="button" aria-label={dayName(long, day)}
                aria-pressed={item.days.includes(day)}
                onClick={() => replace(index, { days: item.days.includes(day) ? item.days.filter(x=>x!==day) : [...item.days,day] })}>
                {dayName(short, day)}
              </button>)}
            </div>
            <button type="button" className="recIconButton recScheduleRemove" title={r("schedule_remove")}
              aria-label={r("schedule_remove") + " " + (index + 1)} onClick={() => changeWindows(windows.filter((_,i)=>i!==index))}>
              <RecordingUiIcon name="cancel" />
            </button>
          </div>
          <div className="recScheduleTimes">
            <div className="recScheduleTimeField"><span>{r("schedule_start")}</span>
              <ProductDateTimeField mode="time" label={r("schedule_start")} disabled={busy || allDay} value={clockText(item.start)}
                onChange={value => replace(index, { start: clockMinutes(value) })}/>
            </div>
            <div className="recScheduleTimeField"><span>{r("schedule_end")}</span>
              <ProductDateTimeField mode="time" label={r("schedule_end")} disabled={busy || allDay} value={clockText(item.end)}
                onChange={value => replace(index, { end: clockMinutes(value) })}/>
            </div>
            <label className="recScheduleAllDay"><input type="checkbox" checked={allDay}
              onChange={() => replace(index, allDay ? {start:480,end:1080} : {start:0,end:0})}/>{r("schedule_all_day")}</label>
            {Number.isInteger(item.start) && Number.isInteger(item.end) && item.end < item.start
              && <small>{r("schedule_next_day")}</small>}
          </div>
        </fieldset>;
      })}
    </div>
    {showError && <p className="recScheduleError" role="status">{r(problem)}</p>}
  </div>;
}
