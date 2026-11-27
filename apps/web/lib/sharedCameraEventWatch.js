const PRESENCE_MS = 4000;
const PEER_TTL_MS = 12000;
const ELECTION_MS = 125;
const validScope = (value) => typeof value === "string" && /^[a-f0-9]{64}$/.test(value);

export function waitWithAbort(win, millis, signal) {
  return new Promise(resolve => {
    if (signal.aborted) { resolve(); return; }
    const finish = () => {
      win.clearTimeout(timer);
      signal.removeEventListener("abort", finish);
      resolve();
    };
    const timer = win.setTimeout(finish, millis);
    signal.addEventListener("abort", finish, { once: true });
  });
}

/** One event reader per browser session; local broadcast works over plain HTTP. */
export function shareCameraEventWatch({ scope, win, doc, current, watch, apply, initial = null }) {
  const name = validScope(scope) ? "kmvms:camera-events:" + scope : "";
  let channel;
  if (name && typeof win.BroadcastChannel === "function") {
    try { channel = new win.BroadcastChannel(name); } catch (_) {}
  }
  if (!channel) {
    const controller = new AbortController();
    void watch(controller.signal, (value) => {
      if (!controller.signal.aborted && current()) apply(value);
    });
    return () => controller.abort();
  }

  const id = Array.from(win.crypto.getRandomValues(new Uint32Array(3)), value => value.toString(16).padStart(8, "0")).join("");
  let running = null, heartbeat, election, stopped = false, last = initial;
  const peers = new Map();
  const visible = () => doc.visibilityState === "visible";
  const available = () => !stopped && channel && current();
  const post = (kind, extra) => {
    if (channel) channel.postMessage({ kind, id, visible: visible(), leading: Boolean(running), ...extra });
  };
  const selected = () => {
    const now = win.performance.now();
    let best = { id, visible: visible(), leading: Boolean(running) };
    for (const [key, peer] of peers) {
      if (now - peer.seen > PEER_TTL_MS) { peers.delete(key); continue; }
      const preferred = peer.visible !== best.visible ? peer.visible :
        peer.leading !== best.leading ? peer.leading : key < best.id;
      if (preferred) best = { id: key, visible: peer.visible, leading: peer.leading };
    }
    return best.id;
  };
  function demote() {
    win.clearTimeout(election);
    election = undefined;
    const wasLeading = running;
    running?.abort();
    running = null;
    if (wasLeading && available()) post("presence");
  }
  function elect() {
    if (!available() || selected() !== id) { demote(); return; }
    if (running || election !== undefined) return;
    // Let other tabs answer hello, or stop their old request, before starting.
    election = win.setTimeout(() => {
      election = undefined;
      if (!available() || selected() !== id || running) return;
      const controller = new AbortController();
      running = controller;
      post("presence");
      async function lead() {
        if (!available() || selected() !== id || controller.signal.aborted) return;
        await watch(controller.signal, value => {
          if (controller !== running || controller.signal.aborted || !available() || selected() !== id) return;
          last = value;
          apply(value);
          post("result", { value });
        });
      }
      const locks = win.navigator?.locks;
      // A real exclusive lock prevents a transient split at startup on
      // HTTPS. Broadcast election is also supported on ordinary NAS HTTP.
      const work = locks?.request
        ? locks.request(name, { signal: controller.signal }, lead).catch(() => {
          if (!controller.signal.aborted) return lead();
        })
        : lead();
      void work.catch(() => {}).finally(() => {
        if (running === controller) running = null;
      });
    }, ELECTION_MS);
  }
  function receive(event) {
    if (!available()) return;
    const data = event.data;
    if (!data || typeof data.id !== "string" || !/^[a-f0-9]{24}$/.test(data.id) || data.id === id) return;
    if (data.kind === "leave") {
      peers.delete(data.id);
    } else {
      peers.set(data.id, { seen: win.performance.now(), visible: data.visible === true, leading: data.leading === true });
      if (data.kind === "hello") {
        post("presence");
        if (last && running) {
          post("state", { to: data.id, value: { ...last, items: [], changed: false } });
        }
      }
      if ((data.kind === "result" && selected() === data.id || data.kind === "state" && data.to === id)
          && data.value && typeof data.value.cursor === "string"
          && (!last?.cursor || data.value.cursor >= last.cursor)) {
        last = data.value;
        apply(last);
      }
    }
    elect();
  }
  function presence() {
    if (!available()) { demote(); return; }
    post("presence");
    elect();
  }
  function activate() {
    channel.onmessage = receive;
    post("hello");
    heartbeat = win.setInterval(presence, PRESENCE_MS);
    elect();
  }
  function pause() {
    post("leave");
    channel?.close();
    channel = null;
    peers.clear();
    win.clearInterval(heartbeat);
    demote();
  }
  function resume() {
    if (stopped || channel || !current()) return;
    try { channel = new win.BroadcastChannel(name); } catch (_) { return; }
    activate();
  }
  activate();
  doc.addEventListener("visibilitychange", presence);
  win.addEventListener("pagehide", pause);
  win.addEventListener("pageshow", resume);
  return () => {
    stopped = true;
    pause();
    doc.removeEventListener("visibilitychange", presence);
    win.removeEventListener("pagehide", pause);
    win.removeEventListener("pageshow", resume);
  };
}
