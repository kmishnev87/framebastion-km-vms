"""Short-lived receipts for a read-only release lookup. No installer operations."""
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from time import monotonic
from uuid import UUID

from fastapi import HTTPException


class CheckJobs:
    def __init__(self):
        self.lock = Lock()
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="release-check")
        self.pending = None
        self.receipts = {}

    def request(self, actor_id, key, start=None):
        try:
            if str(UUID(key)) != key:
                raise ValueError
        except ValueError:
            raise HTTPException(422, detail="Invalid check ID") from None
        identity = actor_id, key
        with self.lock:
            now = monotonic()
            self.receipts = {k: v for k, v in self.receipts.items() if not v[0].done() or now-v[1] < 300}
            receipt = self.receipts.get(identity)
            if receipt is None:
                if start is None:
                    raise HTTPException(404, detail="Check not found")
                if len(self.receipts) >= 128:
                    raise HTTPException(429, detail="Too many checks")
                if self.pending is None or self.pending.done():
                    self.pending = self.pool.submit(start)
                self.receipts[identity] = (self.pending, now)
                job = self.pending
            else:
                job = receipt[0]
        if not job.done():
            return {"check_id": key, "check_state": "checking", "status": "checking"}
        try:
            return {**job.result(), "check_id": key}
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(500, detail="Release check failed") from None


jobs = CheckJobs()
