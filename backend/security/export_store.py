"""Bounded, expiring storage for generated security export results.

Every export used to be kept in a plain dict forever, so each call to an export endpoint grew the process by the
full size of the exported dataset. Results are now kept for a limited time (NOTEBOOK_API_SECURITY_EXPORT_TTL_SECONDS,
default 3600), up to a number of results (NOTEBOOK_API_SECURITY_EXPORT_MAX, default 100) and a total content size
(NOTEBOOK_API_SECURITY_EXPORT_MAX_BYTES, default 64 MiB); the oldest are evicted first. Expiry is measured on a
monotonic clock from when the result was stored, so it is unaffected by the export's own (caller-supplied)
timestamp and by wall-clock changes.
"""
from __future__ import annotations

import time
from collections import OrderedDict
from threading import Lock
from typing import Callable, Optional

from backend.retention import retention_limit

MAX_EXPORTS_ENV = "NOTEBOOK_API_SECURITY_EXPORT_MAX"
MAX_BYTES_ENV = "NOTEBOOK_API_SECURITY_EXPORT_MAX_BYTES"
TTL_ENV = "NOTEBOOK_API_SECURITY_EXPORT_TTL_SECONDS"
DEFAULT_MAX_EXPORTS = 100
DEFAULT_MAX_BYTES = 64 * 1024 * 1024
DEFAULT_TTL_SECONDS = 3600


class ExportStore:
    """Thread-safe store of export results keyed by export id, bounded by count, bytes and age."""

    def __init__(
        self,
        *,
        max_exports: Optional[int] = None,
        max_bytes: Optional[int] = None,
        ttl_seconds: Optional[float] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_exports = max_exports or retention_limit(MAX_EXPORTS_ENV, DEFAULT_MAX_EXPORTS)
        self.max_bytes = max_bytes or retention_limit(MAX_BYTES_ENV, DEFAULT_MAX_BYTES)
        self.ttl_seconds = ttl_seconds or retention_limit(TTL_ENV, DEFAULT_TTL_SECONDS)
        self._clock = clock
        self._items: OrderedDict = OrderedDict()  # export_id -> (item, size, stored_at), oldest first
        self._bytes = 0
        self._evicted = 0
        self._expired = 0
        self._lock = Lock()

    def put(self, export_id: str, item, size: int) -> None:
        """Store ``item``. A single result larger than the byte budget is still returned to its caller by the
        service, but it is not retained for later retrieval."""
        now = self._clock()
        with self._lock:
            self._expire(now)
            if size > self.max_bytes:
                self._evicted += 1
                return
            self._items[export_id] = (item, size, now)
            self._bytes += size
            while len(self._items) > self.max_exports or self._bytes > self.max_bytes:
                self._remove_oldest()
                self._evicted += 1

    def get(self, export_id: str):
        """The stored item, or None if it is unknown, evicted or expired."""
        now = self._clock()
        with self._lock:
            self._expire(now)
            entry = self._items.get(export_id)
        return entry[0] if entry is not None else None

    def status(self) -> dict:
        with self._lock:
            self._expire(self._clock())
            return {
                "retained": len(self._items),
                "bytes": self._bytes,
                "max_exports": self.max_exports,
                "max_bytes": self.max_bytes,
                "ttl_seconds": self.ttl_seconds,
                "evicted": self._evicted,
                "expired": self._expired,
            }

    def _expire(self, now: float) -> None:
        while self._items:
            _, (_, _, stored_at) = next(iter(self._items.items()))
            if now - stored_at < self.ttl_seconds:
                break
            self._remove_oldest()
            self._expired += 1

    def _remove_oldest(self) -> None:
        _, (_, size, _) = self._items.popitem(last=False)
        self._bytes -= size
