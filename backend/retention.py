"""Bounded in-memory retention for the event, metric and decision logs of the optional subsystems."""
from __future__ import annotations

import os
from collections import deque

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
