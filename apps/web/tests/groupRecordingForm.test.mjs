import assert from "node:assert/strict";
import test from "node:test";
import { groupRecordingForm } from "../lib/recordingCenter.js";

const saved = { enabled: false, prebuffer_seconds: 30, postrecord_minutes: 2, revision: 4 };

test("a change in the checkbox alone enables an explicit save in both directions", () => {
  assert.equal(groupRecordingForm(saved, null).payload, null);
  assert.deepEqual(groupRecordingForm(saved, { ...saved, enabled: true }).payload, {
    enabled: true, prebuffer_seconds: 30, postrecord_minutes: 2, expected_revision: 4,
  });
  const armed = { ...saved, enabled: true, revision: 5 };
  assert.deepEqual(groupRecordingForm(armed, { ...armed, enabled: false }).payload, {
    enabled: false, prebuffer_seconds: 30, postrecord_minutes: 2, expected_revision: 5,
  });
  assert.equal(groupRecordingForm(saved, { ...saved }).payload, null);
});

test("the draft saves the switch and both timings together, including zero", () => {
  const values = { ...saved, enabled: true, prebuffer_seconds: "0", postrecord_minutes: 5 };
  assert.deepEqual(groupRecordingForm(saved, values).payload, {
    enabled: true, prebuffer_seconds: 0, postrecord_minutes: 5, expected_revision: 4,
  });
  for (const bad of ["", "-1", "121", "3.4", "1e2", "0030"]) {
    const state = groupRecordingForm(saved, { ...values, prebuffer_seconds: bad });
    assert.equal(state.enabled, true);
    assert.equal(state.valid, false);
    assert.equal(state.dirty, true);
    assert.equal(state.payload, null);
  }
  assert.equal(groupRecordingForm(saved, { ...values, postrecord_minutes: 0 }).payload, null);
});

test("refresh cannot apply a stale draft over newer settings", () => {
  const stale = groupRecordingForm({ ...saved, revision: 5 }, { ...saved, enabled: true });
  assert.equal(stale.enabled, true);
  assert.equal(stale.conflict, true);
  assert.equal(stale.payload, null);
  assert.equal(groupRecordingForm(null, { ...saved, enabled: true }).payload, null);
});
