import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";
import vm from "node:vm";
import {
  buildDashboardStatusSummary, runtimeStatusUserIdentity, shouldStopRuntimeStatusPolling,
  systemHealthIndicatorModel, userCanReadRuntimeStatus,
} from "../lib/operatorWarnings.js";
import { createRuntimeHealthStore, RUNTIME_STATUS_FRESHNESS_MS } from "../lib/runtimeStatusCache.js";

const user = { id: 7, role: "owner", permissions: ["run_diagnostics"] };
const key = JSON.stringify(["7", "owner", ["run_diagnostics"]]);
const fixture = (second, severity = "ok") => ({
  generated_at_utc: `2026-12-02T08:00:${String(second).padStart(2, "0")}Z`,
  system_timezone: "Asia/Yekaterinburg",
  domains: Object.fromEntries(["storage", "cameras", "live", "recorder", "retention", "reconciliation"]
    .map(name => [name, { severity: name === "storage" ? severity : "ok" }])),
});
const read = path => fs.readFileSync(new URL(`../${path}`, import.meta.url), "utf8");
const source = read("components/SystemHealthIndicator.js");
const hook = source.slice(source.indexOf("export function useSystemHealthStatus("), source.indexOf("\nexport default function")).replace("export function ", "function ");
const settle = async () => { for (let tick = 0; tick < 25; tick += 1) await Promise.resolve(); };

function harness() {
  let now = 1000, session = "session-a";
  const store = createRuntimeHealthStore(() => now);
  return {
    store,
    advance(ms) { now += ms; },
    session(value) { session = value; },
    mount(options = {}) {
      const state = [], effects = [], requests = [], intervals = new Map(), timers = new Map(), listeners = new Map();
      let cursor = 0, nextTimer = 0;
      const events = {
        addEventListener(name, fn) { if (!listeners.has(name)) listeners.set(name, new Set()); listeners.get(name).add(fn); },
        removeEventListener(name, fn) { listeners.get(name)?.delete(fn); },
      };
      const context = {
        buildDashboardStatusSummary, runtimeStatusUserIdentity, shouldStopRuntimeStatusPolling,
        systemHealthIndicatorModel, userCanReadRuntimeStatus, RUNTIME_STATUS_FRESHNESS_MS,
        runtimeHealthStore: store, REFRESH_MS: 30000, RUNTIME_EVENTS: ["kmvms:camera-runtime-changed", "kmvms:live-runtime-changed"],
        Date: { now: () => now, parse: Date.parse }, emptySnapshot: () => null,
        useAuthSession: () => session,
        captureAuthSession() { const owner = session; return () => Boolean(session && owner === session); },
        useSyncExternalStore: (_subscribe, getSnapshot) => getSnapshot(),
        useState(initial) {
          const index = cursor++;
          if (!(index in state)) state[index] = typeof initial === "function" ? initial() : initial;
          return [state[index], value => { state[index] = typeof value === "function" ? value(state[index]) : value; }];
        },
        useEffect(fn, deps) {
          const index = cursor++;
          const previous = effects[index];
          if (!previous || deps.some((dep, i) => dep !== previous.deps[i])) effects[index] = { fn, deps, cleanup: previous?.cleanup };
        },
        getSystemRuntimeStatus: options => new Promise((resolve, reject) => requests.push({ ...options, resolve, reject })),
        setInterval(fn, ms) { const id = ++nextTimer; intervals.set(id, { fn, ms }); return id; },
        clearInterval(id) { intervals.delete(id); },
        setTimeout(fn, ms) { const id = ++nextTimer; timers.set(id, { fn, ms }); return id; },
        clearTimeout(id) { timers.delete(id); },
        window: events,
      };
      vm.runInNewContext(`${hook}\nthis.useStatus = useSystemHealthStatus;`, context);
      return {
        requests, intervals, timers,
        render(currentUser = user) { cursor = 0; return context.useStatus(currentUser, options); },
        effects() { for (const effect of effects.filter(Boolean)) if (effect.fn) {
          effect.cleanup?.(); effect.cleanup = effect.fn(); effect.fn = null;
        } },
        pulse() { for (const { fn } of intervals.values()) fn(); },
        dispatch(name) { for (const handler of listeners.get(name) || []) handler(); },
        flushRefresh() { for (const [id, timer] of timers) if (timer.ms === 200) { timers.delete(id); timer.fn(); } },
        unmount() { for (const effect of effects.filter(Boolean)) effect.cleanup?.(); },
      };
    },
  };
}

test("full and light reports share the latest confirmed summary without prolonging cached samples", () => {
  const h = harness();
  const store = h.store;
  let notifications = 0;
  const stop = store.subscribe(() => notifications++);
  store.select(key, "session-a");
  const { scope } = store.read(key, "session-a");
  const update = (second, overview, severity) => {
    const data = fixture(second, severity);
    store.accept(scope, data, buildDashboardStatusSummary(data), overview);
  };
  update(2, true);
  const confirmedAt = store.read(key, "session-a").report.confirmedAt;
  h.advance(400);
  update(2, false);
  assert.ok(store.read(key, "session-a").report.full);
  assert.equal(store.read(key, "session-a").report.confirmedAt, confirmedAt);
  update(1, true, "error");
  update(2, true, "error");
  assert.equal(store.read(key, "session-a").report.summary.severity, "ok");
  assert.equal(notifications, 3);
  update(3, false, "error");
  assert.equal(store.read(key, "session-a").report.summary.severity, "error");
  assert.equal(store.read(key, "session-b"), null);
  store.deny(scope);
  update(4, false);
  assert.equal(store.read(key, "session-a").report, null);
  assert.equal(store.read(key, "session-a").denied, true);
  stop();
});

test("the header remains available on cold load and read-only on the full report route", async () => {
  const h = harness();
  const first = h.mount(), header = h.mount({ enabled: false }), full = h.mount({ overview: false });
  assert.equal(first.render().state, "unknown");
  assert.equal(first.render().visible, true);
  first.effects();
  first.requests[0].resolve(fixture(1)); await settle();
  assert.equal(first.render().state, "healthy");
  first.unmount();
  assert.equal(header.render().state, "healthy");
  header.effects(); full.render(); full.effects();
  assert.equal(header.requests.length, 0);
  assert.equal(full.requests[0].overview, false);
  full.requests[0].resolve(fixture(2, "warning")); await settle();
  assert.equal(header.render().state, "problem");
  assert.equal(header.render().checkedAt, full.render().checkedAt);
  assert.ok(full.render().runtimeStatus);
  assert.equal([...full.intervals.values()][0].ms, 30000);
  full.pulse(); full.requests[1].reject({ status: 503 }); await settle();
  assert.equal(header.render().state, "problem");
  assert.equal(full.render().stale, false);
  h.advance(RUNTIME_STATUS_FRESHNESS_MS);
  assert.equal(header.render().state, "stale");
  assert.equal(header.render().hasProblems, true);
  assert.equal(full.render().checkedAt, fixture(2).generated_at_utc);
  full.pulse(); full.requests[2].resolve(fixture(3, "unknown")); await settle();
  assert.equal(full.render().state, "unknown");
  assert.equal(header.render().state, "unknown", "a successful but partial report isn't proof of health");
  header.unmount(); full.unmount();
});

test("runtime changes coalesce; real denial and account changes clear the shared snapshot", async () => {
  const h = harness();
  const reader = h.mount();
  reader.render(); reader.effects();
  reader.dispatch("kmvms:camera-runtime-changed"); reader.dispatch("kmvms:live-runtime-changed"); reader.flushRefresh();
  assert.equal(reader.requests.length, 1);
  reader.requests[0].resolve(fixture(1)); await settle();
  reader.flushRefresh();
  assert.equal(reader.requests[1].force, true);
  reader.requests[1].reject({ status: 403 }); await settle();
  assert.equal(reader.render().visible, false);
  assert.equal(reader.intervals.size, 0);
  assert.equal(reader.render().summary, null);
  reader.effects();
  reader.dispatch("kmvms:camera-runtime-changed"); reader.flushRefresh();
  assert.equal(reader.requests.length, 2);
  h.session("session-b");
  assert.equal(reader.render().summary, null);
  reader.effects(); reader.requests[2].resolve(fixture(2)); await settle();
  assert.equal(reader.render().state, "healthy");
  reader.pulse();
  h.session("session-c");
  reader.render(); reader.effects();
  reader.requests[3].resolve(fixture(3)); await settle();
  assert.equal(reader.render().summary, null);
  assert.equal(reader.render({ ...user, permissions: [] }).visible, false);
  reader.effects();
  assert.equal(h.store.read(key, "session-b"), null);
  reader.unmount();
});

assert.doesNotMatch(read("lib/runtimeStatusCache.js"), /localStorage|sessionStorage|indexedDB/);
assert.match(read("app/system-status/page.js"), /useState\(\(\) => Boolean\(currentUser\) && !loading\)/);
