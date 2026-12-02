"""Thread-safe sliding window rate limiter with pluggable store abstraction."""

from __future__ import annotations

import math
import threading
import time
from collections import defaultdict, deque
from typing import NamedTuple, Protocol


class RateLimitDecision(NamedTuple):
    """Outcome of a single rate-limit evaluation."""

    allowed: bool
    retry_after_seconds: int
    remaining: int


class RateLimitStore(Protocol):
    """Abstraction allowing future migration to Redis for multi-worker deployments."""

    def check_and_increment(
        self, key: str, limit: int, window_seconds: int
    ) -> RateLimitDecision:
        """Record a request attempt if within quota and return the decision."""
        ...

    def reset(self) -> None:
        """Clear stored counters (primarily for isolated tests)."""
        ...


class InMemorySlidingWindowStore:
    """In-process thread-safe sliding-window rate limiter for local/single-worker deployments."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = defaultdict(deque)

    def check_and_increment(
        self, key: str, limit: int, window_seconds: int
    ) -> RateLimitDecision:
        now = time.monotonic()
        cutoff = now - float(window_seconds)

        with self._lock:
            bucket = self._buckets[key]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= limit:
                oldest = bucket[0]
                retry_after = max(1, math.ceil((oldest + float(window_seconds)) - now))
                return RateLimitDecision(
                    allowed=False,
                    retry_after_seconds=retry_after,
                    remaining=0,
                )

            bucket.append(now)
            remaining = max(0, limit - len(bucket))
            return RateLimitDecision(
                allowed=True,
                retry_after_seconds=0,
                remaining=remaining,
            )

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
