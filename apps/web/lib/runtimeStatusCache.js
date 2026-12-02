// Memory only. The overview and full report share one latest observation.
export const RUNTIME_STATUS_FRESHNESS_MS = 90000;

export function createRuntimeHealthStore(now = () => Date.now()) {
  let state = null;
  const listeners = new Set();
  const publish = next => {
    state = next;
    for (const listener of listeners) listener();
  };
  function read(identity, session) {
    return state && state.scope.identity === identity && state.scope.session === session ? state : null;
  }
  return {
    read,
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    select(identity, session) {
      if (!identity || !session) {
        if (state) publish(null);
      } else if (!read(identity, session)) {
        publish({ scope: { identity, session }, denied: false, report: null });
      }
    },
    accept(scope, data, summary, overview) {
      if (!scope || scope !== state?.scope || state.denied) return;
      const checkedAt = data.generated_at_utc || data.generated_at;
      const sample = Date.parse(checkedAt);
      if (!Number.isFinite(sample)) return;
      const last = state.report;
      // Older late/cached responses cannot replace a newer snapshot. At the
      // same instant keep the full report and never renew freshness on a cache hit.
      if (last && (sample < last.sample || (sample === last.sample && (overview || last.full)))) return;
      publish({ ...state, report: { sample, checkedAt, timezone: data.system_timezone, summary,
        full: overview ? null : data, confirmedAt: sample === last?.sample ? last.confirmedAt : now() } });
    },
    deny(scope) {
      if (scope && scope === state?.scope && !state.denied) publish({ ...state, report: null, denied: true });
    },
  };
}

export const runtimeHealthStore = createRuntimeHealthStore();

export function createRuntimeStatusRequestCache(now = () => Date.now(), backoff = false) {
  let current = null;
  return (session, fetcher, { force = false } = {}) => {
    if (!session) return Promise.reject(Object.assign(new Error('Sign in required'), { status: 401 }));
    if (current?.session !== session) current = { session, promise: null, data: null, updatedAt: 0 };
    const owner = current;
    if (owner.promise) return owner.promise;
    if (backoff && owner.error && now() < owner.retryAt) return Promise.reject(owner.error);
    if (!force && owner.data && now() - owner.updatedAt < 30000) return Promise.resolve(owner.data);
    const request = Promise.resolve(fetcher()).then(data => {
      if (current === owner) { owner.data = data; owner.updatedAt = now(); owner.error = null; owner.failures = 0; }
      return data;
    }).catch(error => {
      if (backoff && current === owner) {
        owner.error = error;
        owner.failures = Math.min(4, (owner.failures || 0) + 1);
        owner.retryAt = now() + Math.min(120_000, 5_000 * 2 ** (owner.failures - 1));
      }
      throw error;
    }).finally(() => { if (owner.promise === request) owner.promise = null; });
    owner.promise = request;
    return request;
  };
}

export const runtimeStatusRequestCache = createRuntimeStatusRequestCache();
export const runtimeOverviewRequestCache = createRuntimeStatusRequestCache(() => Date.now(), true);
