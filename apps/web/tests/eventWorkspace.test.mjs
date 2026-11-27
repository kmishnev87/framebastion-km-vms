import assert from "node:assert/strict";
import test from "node:test";
import { eventFeedCameraGroups, eventFeedQuery, mergeFeedRows, clusterTimelineEvents, workspaceEventDate, eventRecordingItems, formatEventFeedTimestamp } from "../lib/eventWorkspace.js";

test("event timestamps read time first, with visible double spaces and no seconds or comma", () => {
  const separator = "\u00a0\u00a0—\u00a0\u00a0";
  assert.equal(formatEventFeedTimestamp("2026-11-21T17:42:55Z", "Asia/Yekaterinburg"), `22:42${separator}21.11.2026`);
  assert.equal(formatEventFeedTimestamp("2026-11-20T19:02:55Z", "Asia/Yekaterinburg"), `00:02${separator}21.11.2026`);
  assert.equal(formatEventFeedTimestamp("2026-11-20T19:02:55Z", "Asia/Yekaterinburg", "en-US"), `00:02${separator}11/21/2026`);
  assert.equal(formatEventFeedTimestamp("invalid"), "");
});

test("a workspace seek keeps the NAS calendar and the preceding file's fractional start", () => {
  assert.equal(workspaceEventDate("2026-11-23T23:59:59.456").toISOString(),"2026-11-23T23:59:59.456Z");
  assert.ok(Number.isNaN(workspaceEventDate("2026-11-23T23:59:59+05:00").getTime()));
});

test("verified feed segments preserve the regular viewer's scoped download action", () => {
  const item={segment_id:9,archive_root_id:"disk-2",recording_ref:"segment:9:root:disk-2",offset_sec:2.75};
  const [candidate]=eventRecordingItems({segments:[item]});
  assert.equal(candidate.availability_status,"available");
  assert.equal(candidate.download_available,true);
  assert.equal(candidate.recording_ref,item.recording_ref);
  assert.equal(candidate.offset_sec,2.75);
  assert.deepEqual(eventRecordingItems({segments:[item,{...item,offset_sec:-1}]}),[]);
});

test("filter calendar bounds are NAS-local, independent of the frozen cursor", () => {
  const through = "2026-11-23T18:20:00.456Z", older = "2026-11-23T17:00:00.000000|test";
  const query = new URLSearchParams(eventFeedQuery(
    {from:"2026-11-20",to:"2026-11-22",camera:"on-screen",kind:"vehicle",source:"ai"}, through, older, [3,"2","3"]));
  assert.equal(query.get("camera_ids"), "2,3");
  assert.equal(query.get("kind"), "vehicle");
  assert.equal(query.get("source"), "ai");
  assert.equal(query.get("since"), "2026-11-20T00:00:00");
  assert.equal(query.get("until"), "2026-11-22T23:59:59.999999");
  assert.equal(query.get("through"), through);
  assert.equal(query.get("older"), older);
  const one = new URLSearchParams(eventFeedQuery({from:"2026-11-20",camera:"4"}));
  assert.equal(one.get("camera_id"), "4");
  assert.equal(one.get("until"), "2026-11-20T23:59:59.999999");
  assert.equal(new URLSearchParams(eventFeedQuery({ camera:"on-screen" })).get("camera_ids"), "");
});

test("newest real captures first, without duplicate rows between pages", () => {
  const row = (id, second) => ({id, occurred_at: "2026-11-20T00:00:" + second + "Z"});
  assert.deepEqual(mergeFeedRows([row("a","11"),row("b","07")],[row("c","09"),row("b","07"),row("d","02")])
    .map(item=>item.id), ["a","c","b","d"]);
});

test("the feed groups retained cameras and filters by ID even when names match", () => {
  const { active, archived } = eventFeedCameraGroups([
    { id:21, name:"Driveway", deleted:true, value:"camera:21" },
    { id:42, name:"Driveway", deleted:false, value:"camera:42" },
    { value:"legacy camera", name:"Legacy" },
  ]);
  assert.deepEqual(active.map(camera=>camera.id), ["42"]);
  assert.deepEqual(archived.map(camera=>camera.id), ["21"]);
  assert.equal(new URLSearchParams(eventFeedQuery({ camera:archived[0].id })).get("camera_id"), "21");
});

test("timeline merges overlapping hit areas without losing any event", () => {
  const groups = clusterTimelineEvents([-10, 0, 14, 18, 74, 101].map(ms=>({ms})),0,100,100);
  assert.deepEqual(groups.map(group=>group.events.map(item=>item.ms)), [[0,14],[18],[74]]);
});
