"""
Bounded LRU + TTL dictionary cache utilities for ORCA.
Provides an OrderedDict-backed cache that preserves dict semantics (.get, .clear,
in, [], len) while enforcing both a maximum entry count (LRU eviction) and
time-to-live expiration.
"""

from collections import OrderedDict
import time
from typing import Any, Callable, Dict, Optional


class BoundedTTLCache(OrderedDict):
    """
    OrderedDict-backed LRU + TTL cache.

    Supports storing either `(timestamp, value)` tuples (where `timestamp` is
    a numeric epoch seconds float/int matching `time.time()`) or arbitrary values
    (tracked via internal insertion timestamps).
    """

    def __init__(
        self,
        maxsize: int = 128,
        ttl_seconds: Optional[float] = None,
        on_clear: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__()
        self.maxsize = max(1, int(maxsize))
        self.ttl_seconds = float(ttl_seconds) if ttl_seconds is not None else None
        self._inserted_at: Dict[Any, float] = {}
        self._on_clear = on_clear

    def _entry_timestamp(self, key: Any, val: Any) -> Optional[float]:
        if (
            isinstance(val, tuple)
            and len(val) == 2
            and isinstance(val[0], (int, float))
            and not isinstance(val[0], bool)
        ):
            return float(val[0])
        return self._inserted_at.get(key)

    def _is_expired(self, key: Any, val: Any, now: float) -> bool:
        if self.ttl_seconds is None:
            return False
        ts = self._entry_timestamp(key, val)
        if ts is None:
            return False
        return (now - ts) >= self.ttl_seconds

    def prune_expired(self, now: Optional[float] = None) -> int:
        """Remove all expired entries and return the count removed."""
        if self.ttl_seconds is None or not self:
            return 0
        current = time.time() if now is None else now
        expired_keys = [
            k for k, v in list(super().items()) if self._is_expired(k, v, current)
        ]
        for k in expired_keys:
            super().__delitem__(k)
            self._inserted_at.pop(k, None)
        return len(expired_keys)

    def __contains__(self, key: object) -> bool:
        if not super().__contains__(key):
            return False
        val = super().__getitem__(key)
        if self._is_expired(key, val, time.time()):
            super().__delitem__(key)
            self._inserted_at.pop(key, None)
            return False
        return True

    def __getitem__(self, key: Any) -> Any:
        val = super().__getitem__(key)
        if self._is_expired(key, val, time.time()):
            super().__delitem__(key)
            self._inserted_at.pop(key, None)
            raise KeyError(key)
        self.move_to_end(key)
        return val

    def get(self, key: Any, default: Any = None) -> Any:
        if key not in self:
            return default
        return self[key]

    def __setitem__(self, key: Any, value: Any) -> None:
        now = time.time()
        self.prune_expired(now=now)
        if super().__contains__(key):
            self.move_to_end(key)
        super().__setitem__(key, value)
        if (
            isinstance(value, tuple)
            and len(value) == 2
            and isinstance(value[0], (int, float))
            and not isinstance(value[0], bool)
        ):
            self._inserted_at.pop(key, None)
        else:
            self._inserted_at[key] = now
        while len(self) > self.maxsize:
            evicted_key, _ = self.popitem(last=False)
            self._inserted_at.pop(evicted_key, None)

    def __delitem__(self, key: Any) -> None:
        super().__delitem__(key)
        self._inserted_at.pop(key, None)

    def pop(self, key: Any, *args: Any) -> Any:
        self._inserted_at.pop(key, None)
        return super().pop(key, *args)

    def clear(self) -> None:
        super().clear()
        self._inserted_at.clear()
        if self._on_clear is not None:
            self._on_clear()
