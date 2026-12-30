"""Sliding-window rate limiting with a shared (Redis) or in-process backend.

* ``RedisRateLimiter`` – one sorted set per key in Redis, so the limit holds across
  every API replica and worker process. Used when ``REDIS_URL`` is set.
* ``MemoryRateLimiter`` – per-process fallback for development and tests.

Both implement ``check(key) -> (allowed, retry_after_seconds)``. If Redis becomes
unreachable the limiter *fails open to the local limiter* (and logs it) rather than
taking the whole API down – the in-process limit still bounds each replica.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import defaultdict, deque
from typing import Protocol

logger = logging.getLogger(__name__)


class RateLimiter(Protocol):
    limit: int
    window: float

    def check(self, key: str) -> tuple[bool, float]: ...


class MemoryRateLimiter:
    backend = "memory"

    def __init__(self, limit: int, window_seconds: float = 60.0):
        self.limit = limit
        self.window = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str) -> tuple[bool, float]:
        """Return (allowed, retry_after_seconds)."""
        now = time.monotonic()
        with self._lock:
            q = self._hits[key]
            while q and now - q[0] >= self.window:
                q.popleft()
            if len(q) >= self.limit:
                return False, self.window - (now - q[0])
            q.append(now)
            if len(self._hits) > 10_000:  # bound memory: drop idle keys
                for k in [k for k, v in self._hits.items() if not v]:
                    del self._hits[k]
            return True, 0.0


class RedisRateLimiter:
    """Sliding-window log in a Redis sorted set (score = timestamp in ms).

    One MULTI/EXEC round trip: trim old entries, add this hit, count, read the oldest.
    A rejected hit is removed again so that blocked requests don't extend the window.
    """

    backend = "redis"

    def __init__(self, client, limit: int, window_seconds: float = 60.0, prefix: str = "ratelimit",
                 fallback: MemoryRateLimiter | None = None):
        self.client = client
        self.limit = limit
        self.window = window_seconds
        self.prefix = prefix
        self.fallback = fallback or MemoryRateLimiter(limit, window_seconds)
        self._warned = False

    def check(self, key: str) -> tuple[bool, float]:
        rkey = f"{self.prefix}:{key}"
        now_ms = int(time.time() * 1000)
        window_ms = int(self.window * 1000)
        member = f"{now_ms}-{uuid.uuid4().hex[:8]}"
        try:
            pipe = self.client.pipeline(transaction=True)
            pipe.zremrangebyscore(rkey, 0, now_ms - window_ms)
            pipe.zadd(rkey, {member: now_ms})
            pipe.zcard(rkey)
            pipe.zrange(rkey, 0, 0, withscores=True)
            pipe.pexpire(rkey, window_ms)
            _, _, count, oldest, _ = pipe.execute()
            if count > self.limit:
                self.client.zrem(rkey, member)
                oldest_ms = oldest[0][1] if oldest else now_ms
                return False, max(0.0, (oldest_ms + window_ms - now_ms) / 1000)
            self._warned = False
            return True, 0.0
        except Exception as exc:  # Redis down: degrade to the per-process limit, never to "unlimited"
            if not self._warned:
                logger.warning("redis rate limiter unavailable, using in-process fallback: %s", exc)
                self._warned = True
            return self.fallback.check(key)


def build_rate_limiter(redis_url: str | None, limit: int, window_seconds: float, prefix: str,
                       client=None) -> MemoryRateLimiter | RedisRateLimiter:
    if client is None and redis_url:
        import redis

        client = redis.Redis.from_url(redis_url, socket_timeout=0.5, socket_connect_timeout=0.5)
    if client is None:
        return MemoryRateLimiter(limit, window_seconds)
    return RedisRateLimiter(client, limit, window_seconds, prefix=prefix)
