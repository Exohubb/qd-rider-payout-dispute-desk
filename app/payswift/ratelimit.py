"""
app.payswift.ratelimit
======================

A shared rate limiter + circuit breaker that keeps us safely under PaySwift's
cap. PaySwift blocks the WHOLE account for 60s after more than 30 POSTs in any
10s window (every POST counts, including retries), and sends no Retry-After. So
we self-limit well under that and, if we ever do get blocked, we stop sending
until the block clears.

Two mechanisms:
  - Token bucket / sliding window: at most `limit` sends per `window` seconds.
  - Circuit breaker: when PaySwift returns 429, we record a "blocked until"
    timestamp and refuse to send until it passes.

Two implementations behind one small interface:
  - RedisRateLimiter : shared across the app and worker processes (production).
  - InMemoryRateLimiter : single-process, used in unit tests.

Defaults: 20 sends / 10s (headroom under PaySwift's 30), 60s breaker on a block.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from typing import Protocol

DEFAULT_LIMIT = 20
DEFAULT_WINDOW_S = 10.0
DEFAULT_BLOCK_S = 60.0


class RateLimiter(Protocol):
    """Send-gate interface used by the payout sender/worker."""

    def acquire(self) -> bool:
        """Return True if a send is allowed right now (and consume a token)."""
        ...

    def trip_breaker(self, seconds: float = DEFAULT_BLOCK_S) -> None:
        """Record that PaySwift blocked us; stop sending for `seconds`."""
        ...

    def blocked_for(self) -> float:
        """Seconds remaining on the breaker (0 if not blocked)."""
        ...


class InMemoryRateLimiter:
    """Thread-safe single-process limiter for tests and local runs."""

    def __init__(self, limit: int = DEFAULT_LIMIT, window_s: float = DEFAULT_WINDOW_S) -> None:
        self.limit = limit
        self.window_s = window_s
        self._events: deque[float] = deque()
        self._blocked_until = 0.0
        self._lock = threading.Lock()

    def acquire(self) -> bool:
        now = time.monotonic()
        with self._lock:
            if now < self._blocked_until:
                return False
            while self._events and self._events[0] <= now - self.window_s:
                self._events.popleft()
            if len(self._events) >= self.limit:
                return False
            self._events.append(now)
            return True

    def trip_breaker(self, seconds: float = DEFAULT_BLOCK_S) -> None:
        with self._lock:
            self._blocked_until = time.monotonic() + seconds

    def blocked_for(self) -> float:
        with self._lock:
            return max(0.0, self._blocked_until - time.monotonic())


class RedisRateLimiter:
    """Cross-process limiter using a Redis sorted-set sliding window + a
    breaker key. Shared by the app and worker so the whole system respects one
    global budget."""

    def __init__(
        self,
        redis_client: object,
        limit: int = DEFAULT_LIMIT,
        window_s: float = DEFAULT_WINDOW_S,
        key_prefix: str = "payswift",
    ) -> None:
        self._r = redis_client
        self.limit = limit
        self.window_s = window_s
        self._window_key = f"{key_prefix}:rl:window"
        self._blocked_key = f"{key_prefix}:rl:blocked_until"

    def acquire(self) -> bool:
        now = time.time()
        if self.blocked_for() > 0:
            return False
        # Sliding window via ZSET: drop old, count, and add if under the limit.
        r = self._r
        r.zremrangebyscore(self._window_key, 0, now - self.window_s)  # type: ignore[attr-defined]
        count = r.zcard(self._window_key)  # type: ignore[attr-defined]
        if count >= self.limit:
            return False
        r.zadd(self._window_key, {str(uuid.uuid4()): now})  # type: ignore[attr-defined]
        r.expire(self._window_key, int(self.window_s) + 1)  # type: ignore[attr-defined]
        return True

    def trip_breaker(self, seconds: float = DEFAULT_BLOCK_S) -> None:
        until = time.time() + seconds
        self._r.set(self._blocked_key, until, ex=int(seconds) + 1)  # type: ignore[attr-defined]

    def blocked_for(self) -> float:
        raw = self._r.get(self._blocked_key)  # type: ignore[attr-defined]
        if not raw:
            return 0.0
        try:
            until = float(raw)
        except (TypeError, ValueError):
            return 0.0
        return max(0.0, until - time.time())


def make_rate_limiter(redis_url: str | None = None) -> RateLimiter:
    """Build a limiter: Redis-backed when a client can be created, else in-memory."""
    if redis_url:
        try:
            import redis  # local import so tests without redis still work

            client = redis.Redis.from_url(redis_url, decode_responses=True)
            client.ping()
            return RedisRateLimiter(client)
        except Exception:
            # Redis unreachable: degrade to a single-process limiter rather than
            # failing. In compose Redis is always up; this is a safety net.
            pass
    return InMemoryRateLimiter()
