"""Thread-safe bounded in-process TTL cache with stale-on-error lookup."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from typing import Generic, TypeVar

T = TypeVar("T")


class TtlCache(Generic[T]):
    """Bounded cache storing ``(value, fetched_at)`` entries keyed by string.

    Expired entries are retained until overwritten or evicted by ``maxsize`` so
    callers can fall back to the last known value during transient upstream
    outages via :meth:`get_stale`.
    """

    def __init__(self, maxsize: int = 1024) -> None:
        if maxsize < 1:
            msg = "maxsize must be at least 1"
            raise ValueError(msg)
        self._maxsize = maxsize
        self._entries: OrderedDict[str, tuple[T, float]] = OrderedDict()
        self._lock = threading.Lock()

    def get_fresh(self, key: str, ttl_seconds: float) -> T | None:
        """Return the cached value if it is younger than ``ttl_seconds``."""
        if ttl_seconds <= 0:
            return None
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            value, fetched_at = entry
            if now - fetched_at < ttl_seconds:
                self._entries.move_to_end(key)
                return value
            return None

    def get_stale(self, key: str, max_age_seconds: float) -> tuple[T, float] | None:
        """Return ``(value, age_seconds)`` if the entry is younger than ``max_age_seconds``."""
        if max_age_seconds <= 0:
            return None
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            value, fetched_at = entry
            age = now - fetched_at
            if age < max_age_seconds:
                return value, age
            return None

    def set(self, key: str, value: T) -> None:
        """Store ``value`` at the current monotonic timestamp."""
        now = time.monotonic()
        with self._lock:
            self._entries[key] = (value, now)
            self._entries.move_to_end(key)
            while len(self._entries) > self._maxsize:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        """Remove all cached entries."""
        with self._lock:
            self._entries.clear()
