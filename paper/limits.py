from collections import deque
from threading import Lock

from .common import Problem


class ReadLimits:
    """One shared budget per authenticated account in this app instance."""

    def __init__(self, clock):
        self.clock = clock
        self.lock = Lock()
        self.history = {}
        self.active = {}

    def acquire(self, key):
        with self.lock:
            now = self.clock()
            recent = self.history.setdefault(key, deque())
            while recent and recent[0] <= now - 60_000:
                recent.popleft()
            if len(recent) >= 180:
                retry = (recent[0] + 60_000 - now + 999) // 1000
                raise Problem("READ_RATE_LIMIT", 429, retry_after=retry)
            count = self.active.get(key, 0)
            if count >= 8:
                raise Problem("READ_CONCURRENCY_LIMIT", 429, retry_after=1)
            recent.append(now)
            self.active[key] = count + 1

    def release(self, key):
        with self.lock:
            self.active[key] -= 1
            if not self.active[key]:
                del self.active[key]
