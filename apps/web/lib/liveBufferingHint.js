export const LIVE_BUFFER_HINT_DELAY_MS = 650;

// A transport can be connected while the decoder is waiting for more video.
// No polling: only watch for a fresh presented frame during an actual wait.
export function watchLiveBuffering(video, setVisible, {
  schedule = setTimeout, cancel = clearTimeout, isHidden = () => false,
} = {}) {
  let played = false, waiting = false, visible = false, at = 0, timer = null, frame = null;
  const canWatchFrames = typeof video.requestVideoFrameCallback === "function";
  function stop() {
    waiting = false;
    if (timer !== null) { cancel(timer); timer = null; }
    if (frame !== null) { video.cancelVideoFrameCallback?.(frame); frame = null; }
    if (visible) { visible = false; setVisible(false); }
  }
  function watchFrame() {
    if (!canWatchFrames || !waiting || frame !== null) return;
    frame = video.requestVideoFrameCallback(() => {
      frame = null;
      if (!waiting) return;
      // A decoder (notably MSE) can still submit its last buffered frame after
      // "waiting". It has resumed only once a frame arrives with future data.
      if (!video.seeking && video.readyState > 2) stop();
      else watchFrame();
    });
  }
  function start() {
    if (!played || waiting || isHidden() || video.paused || video.ended || video.error || video.readyState > 2) return;
    waiting = true;
    at = Number(video.currentTime || 0);
    timer = schedule(() => {
      timer = null;
      if (waiting && !isHidden()) { visible = true; setVisible(true); }
    }, LIVE_BUFFER_HINT_DELAY_MS);
    watchFrame();
  }
  function playing() {
    played = true;
    if (!canWatchFrames && !video.seeking) stop();
  }
  function progress() {
    if (!canWatchFrames && waiting && !video.seeking && Number(video.currentTime || 0) !== at) stop();
  }
  function reset() { played = false; stop(); }
  const listeners = [["waiting", start], ["stalled", start], ["playing", playing], ["timeupdate", progress],
    ["pause", stop], ["emptied", reset], ["ended", reset], ["error", reset]];
  for (const [event, listener] of listeners) video.addEventListener(event, listener);
  return () => {
    for (const [event, listener] of listeners) video.removeEventListener(event, listener);
    stop();
  };
}
