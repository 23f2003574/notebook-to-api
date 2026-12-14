"""Response cache for GET results.

Entries are keyed by request identity *and* by the caller's scope (client or principal), so one client is never
served a response cached for another. Every entry expires: an explicit ``ttl_seconds``, else the cache default,
else NOTEBOOK_API_RESPONSE_CACHE_TTL_SECONDS (300). The number of entries is capped by
NOTEBOOK_API_RESPONSE_CACHE_MAX_ENTRIES (10000): expired entries are dropped first, then the least recently used.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from threading import Lock
from typing import Any, Optional
from urllib.parse import quote

from ..retention import retention_limit

TTL_ENV = "NOTEBOOK_API_RESPONSE_CACHE_TTL_SECONDS"
MAX_ENTRIES_ENV = "NOTEBOOK_API_RESPONSE_CACHE_MAX_ENTRIES"
DEFAULT_TTL_SECONDS = 300
DEFAULT_MAX_ENTRIES = 10_000
_SCOPE_MARKER = "#scope="


def _key_path(key: str) -> str:
    return key.split(_SCOPE_MARKER, 1)[0].split(":", 1)[1].split("?")[0]


@dataclass
class CacheContext:
    """Request/response state threaded through the response cache for a single call."""

    method: str
    path: str
    query_params: dict = field(default_factory=dict)
    status_code: Optional[int] = None
    body: Any = None
    headers: dict = field(default_factory=dict)
    ttl_seconds: Optional[float] = None
    scope: Optional[str] = None  # who the response is for (client or principal); None is the anonymous scope

    def to_dict(self) -> dict:
        return {
            "scope": self.scope,
            "method": self.method,
            "path": self.path,
            "query_params": self.query_params,
            "status_code": self.status_code,
            "body": self.body,
            "headers": self.headers,
            "ttl_seconds": self.ttl_seconds,
        }


@dataclass(frozen=True)
class CachedResponse:
    """A single cached HTTP response."""

    key: str
    status_code: int
    body: Any
    headers: dict
    created_at: datetime
    expires_at: Optional[datetime]

    def is_expired(self, *, now: Optional[datetime] = None) -> bool:
        if self.expires_at is None:
            return False
        return (now or datetime.now(timezone.utc)) >= self.expires_at

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "status_code": self.status_code,
            "body": self.body,
            "headers": self.headers,
            "created_at": self.created_at.isoformat(),
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
        }


class ResponseCacheMiddleware:
    """Caches GET responses by request identity, with TTL expiration and invalidation."""

    def __init__(self, *, default_ttl_seconds: Optional[float] = None, max_entries: Optional[int] = None) -> None:
        if default_ttl_seconds is None:
            default_ttl_seconds = float(retention_limit(TTL_ENV, DEFAULT_TTL_SECONDS))
        if default_ttl_seconds <= 0:
            raise ValueError("default_ttl_seconds must be positive")
        self.default_ttl_seconds = default_ttl_seconds
        self.max_entries = max_entries if max_entries is not None else retention_limit(MAX_ENTRIES_ENV, DEFAULT_MAX_ENTRIES)
        if self.max_entries < 1:
            raise ValueError("max_entries must be positive")
        self._entries: OrderedDict = OrderedDict()
        self._lock = Lock()
        self._hits = 0
        self._misses = 0
        self._expirations = 0
        self._evictions = 0

    def cache_key(
        self, method: str, path: str, query_params: Optional[dict] = None, scope: Optional[str] = None
    ) -> str:
        normalized = "&".join(f"{k}={v}" for k, v in sorted((query_params or {}).items()))
        suffix = f"?{normalized}" if normalized else ""
        scoped = f"{_SCOPE_MARKER}{quote(scope, safe='')}" if scope is not None else ""
        return f"{method.upper()}:{path}{suffix}{scoped}"

    def before_request(self, context: CacheContext) -> Optional[CachedResponse]:
        if context.method.upper() != "GET":
            return None
        key = self.cache_key(context.method, context.path, context.query_params, context.scope)
        with self._lock:
            cached = self._entries.get(key)
            if cached is None:
                self._misses += 1
                return None
            if cached.is_expired():
                del self._entries[key]
                self._expirations += 1
                self._misses += 1
                return None
            self._entries.move_to_end(key)
            self._hits += 1
            return cached

    def after_response(self, context: CacheContext) -> Optional[CachedResponse]:
        if context.method.upper() != "GET":
            return None
        if context.status_code is not None and context.status_code >= 400:
            return None
        key = self.cache_key(context.method, context.path, context.query_params, context.scope)
        now = datetime.now(timezone.utc)
        ttl = context.ttl_seconds if context.ttl_seconds is not None else self.default_ttl_seconds
        if ttl is not None and ttl <= 0:
            raise ValueError("ttl_seconds must be positive")
        cached = CachedResponse(
            key=key,
            status_code=context.status_code or 200,
            body=context.body,
            headers=dict(context.headers),
            created_at=now,
            expires_at=now + timedelta(seconds=ttl),
        )
        with self._lock:
            self._entries[key] = cached
            self._entries.move_to_end(key)
            self._enforce_limit(now)
        return cached

    def _enforce_limit(self, now: datetime) -> None:
        """Called with the lock held: drop expired entries, then the least recently used, down to max_entries."""
        if len(self._entries) <= self.max_entries:
            return
        for key in [k for k, entry in self._entries.items() if entry.is_expired(now=now)]:
            del self._entries[key]
            self._expirations += 1
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)
            self._evictions += 1

    def invalidate(self, *, key: Optional[str] = None, path: Optional[str] = None) -> int:
        with self._lock:
            if key is not None:
                if key in self._entries:
                    del self._entries[key]
                    return 1
                return 0
            if path is not None:
                matches = [k for k in self._entries if _key_path(k) == path]
                for k in matches:
                    del self._entries[k]
                return len(matches)
            count = len(self._entries)
            self._entries.clear()
            return count

    def list_cached(self) -> list:
        with self._lock:
            return list(self._entries.values())

    def stats(self) -> dict:
        with self._lock:
            return {
                "size": len(self._entries),
                "hits": self._hits,
                "misses": self._misses,
                "expirations": self._expirations,
                "evictions": self._evictions,
                "max_entries": self.max_entries,
                "default_ttl_seconds": self.default_ttl_seconds,
            }


_response_cache_middleware = ResponseCacheMiddleware()


def get_response_cache_middleware() -> ResponseCacheMiddleware:
    return _response_cache_middleware
