"""
app.locks
=========

Per-rider mutual exclusion so a rider's messages are handled one at a time.

Why: the vendor may deliver the same message twice (it retries without a 2xx in
~10s) and a rider can fire several messages in quick succession. Serialising per
rider means dedupe, conversation state and the once-per-day auto-pay counter are
all updated without races, and a duplicate can't trigger a second payout.

Two implementations behind one context-manager interface:
  - RedisLock  : cross-process lock (SET NX PX) used in production, so the app
                 (and any future replicas) coordinate through Redis.
  - LocalLock  : per-process threading locks, used in tests / when Redis is down.

The lock is best-effort with a TTL so a crashed handler can never wedge a rider
forever; message dedupe (the DB primary key) is the real correctness guarantee,
the lock just prevents concurrent work.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager

LOCK_TTL_MS = 15000  # a turn must finish well within this; safety release only
ACQUIRE_TIMEOUT_S = 12.0
POLL_S = 0.05


class LocalLock:
    """Process-local per-rider locks (tests / Redis-less fallback)."""

    def __init__(self) -> None:
        self._locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._guard = threading.Lock()

    @contextmanager
    def rider(self, rider_id: str) -> Iterator[None]:
        with self._guard:
            lock = self._locks[rider_id]
        acquired = lock.acquire(timeout=ACQUIRE_TIMEOUT_S)
        try:
            yield
        finally:
            if acquired:
                lock.release()


class RedisLock:
    """Cross-process per-rider lock using SET NX PX + a unique token."""

    def __init__(self, redis_client: object) -> None:
        self._r = redis_client

    @contextmanager
    def rider(self, rider_id: str) -> Iterator[None]:
        key = f"lock:rider:{rider_id}"
        token = str(uuid.uuid4())
        deadline = time.monotonic() + ACQUIRE_TIMEOUT_S
        got = False
        while time.monotonic() < deadline:
            if self._r.set(key, token, nx=True, px=LOCK_TTL_MS):  # type: ignore[attr-defined]
                got = True
                break
            time.sleep(POLL_S)
        try:
            yield
        finally:
            if got:
                # Only release if we still own it (token match) to avoid freeing
                # a lock another worker acquired after our TTL expired.
                try:
                    current = self._r.get(key)  # type: ignore[attr-defined]
                    if current == token:
                        self._r.delete(key)  # type: ignore[attr-defined]
                except Exception:
                    pass


def make_rider_locks(redis_url: str | None = None):
    """Build a lock provider: Redis when reachable, else process-local."""
    if redis_url:
        try:
            import redis

            client = redis.Redis.from_url(redis_url, decode_responses=True)
            client.ping()
            return RedisLock(client)
        except Exception:
            pass
    return LocalLock()
