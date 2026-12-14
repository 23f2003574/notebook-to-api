"""Bounded in-memory retention for the event, metric and decision logs of the optional subsystems."""
from __future__ import annotations

import os
from collections import deque
from typing import Callable, Iterator, Optional

DEFAULT_RETENTION = 10_000


def retention_limit(name: str, default: int = DEFAULT_RETENTION) -> int:
    """The cap named by environment variable `name` (a positive integer), else `default`."""
    try:
        value = int(os.getenv(name, "").strip() or default)
    except ValueError:
        return default
    return value if value > 0 else default


def bounded_log(name: str, default: int = DEFAULT_RETENTION) -> deque:
    """An append-only log that keeps only the newest `retention_limit(name)` entries."""
    return deque(maxlen=retention_limit(name, default))


class BoundedHistory:
    """The newest ``limit`` entries of a history, oldest first, with an optional lookup index that is kept in step
    with eviction (so it cannot outgrow the history) and a count of how many entries were evicted.

    Not thread-safe: the owning service guards it with its own lock.
    """

    def __init__(self, name: str, default: int = DEFAULT_RETENTION, *, key: Optional[Callable] = None) -> None:
        self.limit = retention_limit(name, default)
        self.limit_env = name
        self.evicted = 0
        self._items: deque = deque()
        self._key = key
        self._index: dict = {}

    def append(self, item) -> None:
        while len(self._items) >= self.limit:
            oldest = self._items.popleft()
            self.evicted += 1
            if self._key is not None:
                self._index.pop(self._key(oldest), None)
        self._items.append(item)
        if self._key is not None:
            self._index[self._key(item)] = item

    def get(self, key):
        return self._index.get(key)

    def status(self) -> dict:
        return {"retained": len(self._items), "limit": self.limit, "evicted": self.evicted}

    def __iter__(self) -> Iterator:
        return iter(self._items)

    def __reversed__(self) -> Iterator:
        return reversed(self._items)

    def __len__(self) -> int:
        return len(self._items)


def prune_finished(store: dict, limit: int, is_finished) -> int:
    """Evict the oldest *finished* entries of an insertion-ordered ``store`` until it holds at most ``limit``
    entries. Entries still in progress are never evicted, so a store full of live work may stay above the limit
    until some of it finishes. Call with the store's lock held. Returns how many were evicted."""
    excess = len(store) - limit
    if excess <= 0:
        return 0
    victims = []
    for key, value in store.items():
        if is_finished(value):
            victims.append(key)
            if len(victims) == excess:
                break
    for key in victims:
        del store[key]
    return len(victims)
