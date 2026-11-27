import { createFrameLayoutAttemptCache, createFrameLayoutJob } from "./frameLayoutJob.js";

// This worker owns one search. A new input replaces its entire budget.
let timer;
let epoch = 0;
const attempts = createFrameLayoutAttemptCache();
self.onmessage = ({ data }) => {
  clearTimeout(timer);
  const version = ++epoch;
  if (!data.request) return;
  const previous = attempts.get(data.request);
  if (previous?.referenceComplete) {
    self.postMessage({ id: data.id, result: previous });
    return;
  }
  const remaining = data.request.deadline - performance.timeOrigin - performance.now();
  const job = createFrameLayoutJob(data.request, Number.isFinite(remaining)
    ? { wallLimitMs: Math.max(0, remaining) } : {});
  let sent;
  function run() {
    if (epoch !== version) return;
    try {
      const result = job.advance(24);
      if (result) {
        attempts.set(data.request, result);
        self.postMessage({ id: data.id, result });
      }
      else {
        const best = job.latest();
        if (best && best !== sent) {
          sent = best;
          self.postMessage({ id: data.id, progress: best });
        }
        timer = setTimeout(run, 0);
      }
    } catch {
      self.postMessage({ id: data.id, result: { status: "error" } });
    }
  }
  timer = setTimeout(run, 0);
};
