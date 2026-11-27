// Memory only: never persist a user's diagnostic snapshot across sign-ins.
export const RUNTIME_STATUS_CACHE_MAX_AGE_MS = 90000;

export function createRuntimeStatusCache(now = () => Date.now()) {
  let entry = null;
  return {
    read(identity, session) {
      if (!identity || !session || entry?.identity !== identity || entry?.session !== session) return null;
      if (!entry.denied && now() - entry.updatedAt > RUNTIME_STATUS_CACHE_MAX_AGE_MS) return null;
      return entry;
    },
    write(identity, session, runtimeStatus, { stale = false, denied = false } = {}) {
      if (!identity || !session) return;
      entry = { identity, session, runtimeStatus: denied ? null : runtimeStatus, stale, denied, updatedAt: now() };
    },
  };
}

export const runtimeStatusCache = createRuntimeStatusCache();
export const runtimeFullStatusCache = createRuntimeStatusCache();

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
