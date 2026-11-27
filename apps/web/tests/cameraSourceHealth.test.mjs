import assert from "node:assert/strict";
import test from "node:test";
import { buildDashboardStatusSummary, buildOperatorWarnings } from "../lib/operatorWarnings.js";
import { canUserAccessRoute } from "../lib/routePermissions.js";
import { statusView } from "../lib/recordingCenter.js";

test("both camera event and AI source faults open the affected camera in AI and Recording", () => {
  const status = { domains: { cameras: { severity: "warning", items: [], source_issues: [
    { kind: "ai", camera_id: 3, retry_available: true, cameras: [{camera_id: 3, recording_state: "recording"}] },
    { kind: "camera", camera_id: 5, cameras: [{camera_id: 5, recording_state: "emergency"}] },
  ] } } };
  const summary = buildDashboardStatusSummary(status);
  assert.equal(summary.severity, "warning");
  assert.equal(summary.problem_count, 2);
  assert.deepEqual(summary.problems.map(problem => [problem.source_issue.kind, problem.action]), [
    ["ai", { href: "/ai-recording#camera-3", label: "Открыть AI и запись" }],
    ["camera", { href: "/ai-recording#camera-5", label: "Открыть AI и запись" }],
  ]);
  assert.equal(summary.problems[0].source_issue.retry_available, true);
  for (const problem of summary.problems) {
    assert.ok(canUserAccessRoute({permissions: ["manage_cameras"]}, problem.action.href));
    assert.ok(!canUserAccessRoute({permissions: ["run_diagnostics"]}, problem.action.href));
  }
  assert.deepEqual(buildOperatorWarnings(status, { domains: ["cameras"] }), []);
});

test("camera row distinguishes confirmed video, failed analysis, and an ordinary pause", () => {
  const row = (actual_status, extra = {}, enabled = true) => ({ recording_enabled: enabled,
    runtime: { actual_status, ai: { phase: "failed" }, ai_managed: true, ...extra } });
  assert.equal(statusView(row("recording")).key, "status_recording_ai_fault");
  assert.equal(statusView(row("source_fault")).key, "status_ai_fault");
  assert.equal(statusView(row("starting", {emergency_requested: true})).key, "status_starting");
  assert.equal(statusView(row("recording", {emergency_recording: true})).key, "emergency_active");
  assert.equal(statusView(row("recording", {emergency_recording: true}, false)).key, "status_paused");
  assert.equal(statusView(row("events_disabled")).tone, "quiet");
  assert.equal(statusView(row("linked_source_unavailable", {source_status: "source_events_disabled"})).tone, "quiet");
  assert.equal(statusView(row("waiting", {ai: {phase: "healthy"}})).tone, "quiet");
});

test("one reachability card does not masquerade as a subscription fault", () => {
  const camera = (camera_id, dependent = false) => ({ camera_id, dependent });
  const reasons = [
    { kind: "camera", cause: "unreachable", camera_id: 3, cameras: [camera(3), camera(5), camera(11, true)] },
    { kind: "camera", cause: "no_response", camera_id: 7, cameras: [camera(7)] },
    { kind: "camera", cause: "subscription", camera_id: 9, cameras: [camera(9)] },
  ];
  const problems = buildDashboardStatusSummary({ domains: { cameras: { severity: "warning", source_issues: reasons } } }).problems;
  assert.deepEqual(new Map(problems.map(problem => [problem.title, problem.action.href])), new Map([
    ["Камеры недоступны", "/cameras"],
    ["Нет ответа по каналу событий", "/ai-recording#camera-7"],
    ["Сбой приёма событий", "/ai-recording#camera-9"],
  ]));
});

test("recording and reachability incidents on one camera do not count it twice", () => {
  const status = { domains: {
    recorder: { severity: "error", safe_reason_codes: ["recorder_heartbeat_stale"] },
    cameras: {
      severity: "error",
      items: [{ camera_id: 12, name: "Driveway", severity: "error", reason_codes: ["recording_failed"] }],
      source_issues: [{ kind: "camera", cause: "unreachable", camera_id: 12,
        cameras: [{ camera_id: 12, name: "Driveway" }] }],
    },
  } };
  const overview = buildDashboardStatusSummary(status);
  assert.equal(overview.problem_count, 3);
  assert.equal(overview.problems.length, 3);
  const cameraRow = overview.rows.find(row => row.domain === "cameras");
  assert.equal(cameraRow.problem_count, 2);
  assert.equal(cameraRow.affected_count, 1);
  assert.equal(overview.rows.find(row => row.domain === "recorder").affected_count, 0);
  assert.ok(overview.problems.some(item => item.id === "camera-recording-errors"));
  assert.ok(overview.problems.some(item => item.id === "camera-source-unreachable"));
});

test("Live groups Main and Sub problems by camera ID, not stream or display name", () => {
  const status = { domains: { live: { severity: "error", items: [
    { camera_id: 1, camera_name: "Camera", stream: "main", severity: "error" },
    { camera_id: "1", camera_name: "Camera", stream: "sub", severity: "error" },
    { camera_id: 2, camera_name: "Camera", stream: "sub", severity: "warning" },
  ] } } };
  const overview = buildDashboardStatusSummary(status);
  assert.equal(overview.problem_count, 2);
  assert.equal(overview.rows.find(row => row.domain === "live").affected_count, 2);
});

test("compact card limits do not truncate incident counts or affected camera totals", () => {
  const issues = Array.from({ length: 9 }, (_, index) => ({
    kind: "camera", camera_id: index + 1, cameras: [{ camera_id: index + 1 }],
  }));
  const status = { domains: { cameras: { severity: "warning", source_issues: issues } } };
  const compact = buildDashboardStatusSummary(status, { limit: 2 });
  assert.equal(compact.problem_count, 9);
  assert.equal(compact.problems.length, 2);
  assert.equal(compact.rows.find(row => row.domain === "cameras").affected_count, 9);
  const detailed = buildDashboardStatusSummary(status, { problemLimit: Infinity });
  assert.equal(detailed.problem_count, 9);
  assert.equal(detailed.problems.length, 9);
});
