import test from "node:test";
import assert from "node:assert/strict";
import { ACTIVE_INTERVAL_MS, IDLE_INTERVAL_MS, MIGRATION_REVISION_EVENT, acceptMigrationRevision,
  migrationRevisionFor, watchMigrationActivity } from "../lib/migrationActivityWatch.js";

test("idle surveillance is sparse, signals from other devices activate 4-second progress, hidden tabs wait", async () => {
  const win = new EventTarget(), doc = new EventTarget();
  doc.visibilityState = "visible";
  const callbacks = new Map(); let nextId = 0;
  win.setTimeout = (fn, delay) => { callbacks.set(++nextId, {fn, delay}); return nextId; };
  win.clearTimeout = id => callbacks.delete(id);
  const fresh = () => new Promise(resolve => queueMicrotask(resolve));
  const delays = () => [...callbacks.values()].map(value => value.delay);
  let active = false, calls = 0, current = true;
  const shown = [];
  const stop = watchMigrationActivity({ win, doc, current: () => current,
    read: async () => { calls++; return active ? {status: "running"} : null; },
    update: (value) => shown.push(value),
  });
  await fresh();
  assert.equal(calls, 1);
  assert.deepEqual(delays(), [IDLE_INTERVAL_MS]);
  active = true;
  acceptMigrationRevision("session-A", "1".repeat(32), win);
  await fresh();
  assert.equal(calls, 2);
  assert.equal(migrationRevisionFor("session-B"), "");
  assert.deepEqual(delays(), [ACTIVE_INTERVAL_MS]);
  acceptMigrationRevision("session-A", "1".repeat(32), win);
  await fresh();
  assert.equal(calls, 2);
  doc.visibilityState = "hidden";
  doc.dispatchEvent(new Event("visibilitychange"));
  win.dispatchEvent(new Event(MIGRATION_REVISION_EVENT));
  assert.deepEqual(delays(), []);
  assert.equal(calls, 2);
  active = false;
  doc.visibilityState = "visible";
  doc.dispatchEvent(new Event("visibilitychange"));
  await fresh();
  assert.equal(shown.at(-1), null);
  assert.deepEqual(delays(), [IDLE_INTERVAL_MS]);
  current = false;
  win.dispatchEvent(new Event("focus"));
  await fresh();
  assert.equal(calls, 3);
  stop();
  assert.deepEqual(delays(), []);
});

test("an activity signal during a request queues a fresh check, never a parallel request", async () => {
  const win = new EventTarget(), doc = new EventTarget();
  doc.visibilityState = "visible";
  win.setTimeout = () => 1;
  win.clearTimeout = () => {};
  const requests = [];
  const stop = watchMigrationActivity({win, doc, current: () => true, update: () => {},
    read: signal => new Promise(resolve => requests.push({ signal, resolve })),
  });
  win.dispatchEvent(new Event(MIGRATION_REVISION_EVENT));
  win.dispatchEvent(new Event(MIGRATION_REVISION_EVENT));
  assert.equal(requests.length, 1);
  requests[0].resolve(null);
  await new Promise(resolve => queueMicrotask(resolve));
  assert.equal(requests.length, 2);
  stop();
  assert.equal(requests[1].signal.aborted, true);
  requests[1].resolve({status: "running"});
});
