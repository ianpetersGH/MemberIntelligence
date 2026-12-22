"""Small, thread-safe bounded TTL/LRU containers shared by local adapters."""

from __future__ import annotations

from collections import OrderedDict
from threading import RLock
from time import monotonic
from typing import Callable, Generic, TypeVar, cast

K = TypeVar("K")
V = TypeVar("V")
_MISSING = object()


class BoundedTTLCache(Generic[K, V]):
    """A dependency-free cache with insertion TTL and least-recently-used eviction."""

    def __init__(
        self,
        *,
        max_entries: int,
        ttl_seconds: float,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be positive")
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self.max_entries = max_entries
        self.ttl_seconds = ttl_seconds
        self._clock = clock
        self._values: OrderedDict[K, tuple[float, V]] = OrderedDict()
        self._lock = RLock()

    def _purge(self, now: float) -> None:
        expired = [key for key, (expires, _value) in self._values.items() if expires <= now]
        for key in expired:
            self._values.pop(key, None)

    def get(self, key: K, default: V | None = None) -> V | None:
        with self._lock:
            now = self._clock()
            self._purge(now)
            item = self._values.get(key)
            if item is None:
                return default
            self._values.move_to_end(key)
            return item[1]

    def put(self, key: K, value: V) -> None:
        with self._lock:
            now = self._clock()
            self._purge(now)
            self._values.pop(key, None)
            self._values[key] = (now + self.ttl_seconds, value)
            self._values.move_to_end(key)
            while len(self._values) > self.max_entries:
                self._values.popitem(last=False)

    def pop(self, key: K, default: V | None = None) -> V | None:
        with self._lock:
            self._purge(self._clock())
            item = self._values.pop(key, _MISSING)
            return default if item is _MISSING else cast(tuple[float, V], item)[1]

    def __len__(self) -> int:
        with self._lock:
            self._purge(self._clock())
            return len(self._values)

    def keys(self) -> tuple[K, ...]:
        with self._lock:
            self._purge(self._clock())
            return tuple(self._values)

    def clear(self) -> None:
        with self._lock:
            self._values.clear()


__all__ = ["BoundedTTLCache"]
