// A slow successful response still belongs to its refresh. Only schedule the
// next background request after this source finishes; leaving cancels it.
export function startCameraOverviewPoll(refresh, {
  schedule = setTimeout, cancel = clearTimeout, visibility = globalThis.document,
} = {}) {
  const controller = new AbortController();
  let timer;
  let running = false;
  let failures = 0;
  function cancelTimer() {
    if (timer !== undefined) cancel(timer);
    timer = undefined;
  }
  async function tick() {
    if (controller.signal.aborted || visibility?.hidden || running) return;
    running = true;
    try {
      const result = await refresh(controller.signal);
      failures = result === false ? Math.min(failures + 1, 4) : 0;
    } catch (_) { failures = Math.min(failures + 1, 4); }
    finally { running = false; }
    if (!controller.signal.aborted && !visibility?.hidden) timer = schedule(tick, Math.min(60_000, 5000 * 2 ** failures));
  }
  function visibilityChanged() {
    cancelTimer();
    if (!visibility.hidden) void tick();
  }
  visibility?.addEventListener("visibilitychange", visibilityChanged);
  void tick();
  return () => {
    controller.abort();
    cancelTimer();
    visibility?.removeEventListener("visibilitychange", visibilityChanged);
  };
}
