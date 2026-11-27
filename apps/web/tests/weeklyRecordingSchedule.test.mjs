import test from "node:test";
import assert from "node:assert/strict";
import { clockMinutes, scheduleProblem, weekBands } from "../lib/recordingSchedule.js";
import { draftForCamera, inlinePolicyControls, inlineSaveProblem, recordingPolicyUpdate, updateMode, updateSource } from "../lib/recordingCenter.js";

const row = {
  camera_id: 3, protocol: "onvif", events_enabled: true, schedule_supported: true, alert_quiet_minutes: 4,
  runtime: { ai_available: true }, policy: { mode: "continuous", source: "camera", profile: "none", revision: 7 },
};

test("scheduled recording reuses only the alert profile and the source selector", () => {
  let draft = updateMode(draftForCamera(row), "scheduled", row);
  assert.equal(inlineSaveProblem([row], row, { revision: 7, draft }), "schedule_add_first");
  draft = {...draft, schedule:{ alerts:"schedule", windows:[{days:[5,1], start:1320, end:420}]}};
  assert.equal(inlineSaveProblem([row], row, { revision: 7, draft }), "");
  const controls = inlinePolicyControls([row], row, draft);
  assert.ok(controls.alertProfile && controls.cameraConditions);
  assert.ok(!controls.preRoll && !controls.profiled);
  const payload = recordingPolicyUpdate(row, draft);
  assert.equal(payload.alert_quiet_minutes, 4);
  assert.equal(payload.policy.profile, "none");
  assert.equal(payload.policy.prebuffer_seconds, 0);
  assert.deepEqual(payload.policy.schedule.windows[0].days, [1,5]);
  assert.equal(payload.policy.schedule.alerts, "schedule");
  assert.equal(recordingPolicyUpdate(row, updateSource(draft, "none")).policy.schedule.alerts, "always");
});

test("only newer clients send a schedule change; existing modes keep the old protocol", () => {
  assert.equal(recordingPolicyUpdate(row, draftForCamera(row)).schedule_capable, undefined);
  const scheduled = {...row, policy: {...row.policy, mode:"scheduled", schedule:{
    alerts: "always", windows:[{days:[1], start:0, end:0}],
  }}};
  const payload = recordingPolicyUpdate(scheduled, updateMode(draftForCamera(scheduled), "continuous", scheduled));
  assert.equal(payload.schedule_capable, true);
  assert.equal(payload.policy.schedule, undefined);
});

test("a weekly preview merges overnight and overlapping selections, including Sunday to Monday", () => {
  const bands = weekBands({windows:[
    {days:[7],start:1320,end:420}, {days:[1],start:360,end:480}, {days:[3],start:0,end:0}
  ]});
  assert.deepEqual(bands[6], [[1320,1440]]);
  assert.deepEqual(bands[0], [[0,480]]);
  assert.deepEqual(bands[2], [[0,1440]]);
  assert.equal(clockMinutes("22:15"), 1335);
  assert.equal(clockMinutes("24:00"), null);
  assert.equal(scheduleProblem({windows:[{days:[1],start:480,end:480}]}), "schedule_time_invalid");
});
