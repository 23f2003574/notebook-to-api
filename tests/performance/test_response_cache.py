import time
from dataclasses import replace
from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.performance.cache_manager import router as cache_manager_router
from backend.performance.response_cache import (
    CacheContext,
    CachedResponse,
    ResponseCacheMiddleware,
    get_response_cache_middleware,
)
from backend.gateway.middleware import MiddlewareContext, MiddlewarePipeline, BUILTIN_MIDDLEWARE_FACTORIES


@pytest.fixture
def cache() -> ResponseCacheMiddleware:
    return ResponseCacheMiddleware()


@pytest.fixture
def client(cache: ResponseCacheMiddleware) -> TestClient:
    app = FastAPI()
    app.include_router(cache_manager_router)
    app.dependency_overrides[get_response_cache_middleware] = lambda: cache
    return TestClient(app)


def test_cache_key_is_deterministic_regardless_of_query_order(cache: ResponseCacheMiddleware):
    key1 = cache.cache_key("GET", "/notebooks", {"b": "2", "a": "1"})
    key2 = cache.cache_key("get", "/notebooks", {"a": "1", "b": "2"})

    assert key1 == key2


def test_before_request_misses_when_nothing_cached(cache: ResponseCacheMiddleware):
    result = cache.before_request(CacheContext(method="GET", path="/notebooks"))

    assert result is None


def test_after_response_caches_get_responses(cache: ResponseCacheMiddleware):
    cache.after_response(CacheContext(method="GET", path="/notebooks", status_code=200, body={"ok": True}))

    cached = cache.before_request(CacheContext(method="GET", path="/notebooks"))

    assert isinstance(cached, CachedResponse)
    assert cached.body == {"ok": True}


def test_after_response_ignores_non_get_methods(cache: ResponseCacheMiddleware):
    cache.after_response(CacheContext(method="POST", path="/notebooks", status_code=200, body={"ok": True}))

    assert cache.before_request(CacheContext(method="POST", path="/notebooks")) is None
    assert cache.stats()["size"] == 0


def test_after_response_ignores_error_responses(cache: ResponseCacheMiddleware):
    cache.after_response(CacheContext(method="GET", path="/notebooks", status_code=500, body={"error": True}))

    assert cache.stats()["size"] == 0


def test_after_response_rejects_non_positive_ttl(cache: ResponseCacheMiddleware):
    with pytest.raises(ValueError):
        cache.after_response(
            CacheContext(method="GET", path="/notebooks", status_code=200, body={}, ttl_seconds=0)
        )


def test_cache_hit_and_miss_tracking(cache: ResponseCacheMiddleware):
    cache.before_request(CacheContext(method="GET", path="/notebooks"))
    cache.after_response(CacheContext(method="GET", path="/notebooks", status_code=200, body={"ok": True}))
    cache.before_request(CacheContext(method="GET", path="/notebooks"))

    stats = cache.stats()
    assert stats["hits"] == 1
    assert stats["misses"] == 1


def test_response_expires_after_ttl(cache: ResponseCacheMiddleware):
    cache.after_response(
        CacheContext(method="GET", path="/notebooks", status_code=200, body={"ok": True}, ttl_seconds=0.01)
    )
    time.sleep(0.02)

    assert cache.before_request(CacheContext(method="GET", path="/notebooks")) is None


def test_invalidate_by_key(cache: ResponseCacheMiddleware):
    cache.after_response(CacheContext(method="GET", path="/notebooks", status_code=200, body={"ok": True}))
    key = cache.cache_key("GET", "/notebooks")

    removed = cache.invalidate(key=key)

    assert removed == 1
    assert cache.before_request(CacheContext(method="GET", path="/notebooks")) is None


def test_invalidate_by_path_removes_all_query_variants(cache: ResponseCacheMiddleware):
    cache.after_response(CacheContext(method="GET", path="/notebooks", status_code=200, body=1))
    cache.after_response(
        CacheContext(method="GET", path="/notebooks", query_params={"page": "2"}, status_code=200, body=2)
    )

    removed = cache.invalidate(path="/notebooks")

    assert removed == 2
    assert cache.stats()["size"] == 0


def test_invalidate_without_args_clears_everything(cache: ResponseCacheMiddleware):
    cache.after_response(CacheContext(method="GET", path="/a", status_code=200, body=1))
    cache.after_response(CacheContext(method="GET", path="/b", status_code=200, body=2))

    removed = cache.invalidate()

    assert removed == 2
    assert cache.stats()["size"] == 0


def test_invalidate_missing_key_returns_zero(cache: ResponseCacheMiddleware):
    assert cache.invalidate(key="missing") == 0


def test_middleware_pipeline_serves_cached_response_on_second_call(cache: ResponseCacheMiddleware):
    pipeline = MiddlewarePipeline()
    before, after = BUILTIN_MIDDLEWARE_FACTORIES["response_caching"]({})
    pipeline.register("response_caching", before=before, after=after)

    import backend.gateway.middleware as middleware_module
    original_getter = middleware_module.get_response_cache_middleware
    middleware_module.get_response_cache_middleware = lambda: cache
    try:
        first = MiddlewareContext(path="/notebooks", method="GET", payload={"status_code": 200})
        pipeline.execute_before(first)
        first.response = {"data": "fresh"}
        pipeline.execute_after(first)

        second = MiddlewareContext(path="/notebooks", method="GET", payload={"status_code": 200})
        pipeline.execute_before(second)

        assert second.short_circuited is True
        assert second.response == {"data": "fresh"}
    finally:
        middleware_module.get_response_cache_middleware = original_getter


def test_api_list_cached_responses(client: TestClient, cache: ResponseCacheMiddleware):
    cache.after_response(CacheContext(method="GET", path="/notebooks", status_code=200, body={"ok": True}))

    response = client.get("/performance/cache/responses")

    assert response.status_code == 200
    body = response.json()
    assert len(body["responses"]) == 1
    assert body["size"] == 1


def test_api_clear_cached_responses(client: TestClient, cache: ResponseCacheMiddleware):
    cache.after_response(CacheContext(method="GET", path="/notebooks", status_code=200, body={"ok": True}))

    response = client.delete("/performance/cache/responses")
    assert response.status_code == 204

    assert cache.stats()["size"] == 0


def test_api_invalidate_by_key(client: TestClient, cache: ResponseCacheMiddleware):
    cache.after_response(CacheContext(method="GET", path="/notebooks", status_code=200, body={"ok": True}))
    key = cache.cache_key("GET", "/notebooks")

    response = client.post("/performance/cache/responses/invalidate", json={"key": key})

    assert response.status_code == 200
    assert response.json()["invalidated"] == 1
    assert cache.stats()["size"] == 0


def test_api_invalidate_by_path(client: TestClient, cache: ResponseCacheMiddleware):
    cache.after_response(CacheContext(method="GET", path="/notebooks", status_code=200, body={"ok": True}))

    response = client.post("/performance/cache/responses/invalidate", json={"path": "/notebooks"})

    assert response.status_code == 200
    assert response.json()["invalidated"] == 1


def test_gateway_cache_never_serves_one_clients_response_to_another():
    from backend.gateway.middleware import MiddlewareContext, ResponseCachingMiddleware
    from backend.performance import response_cache as module

    cache = ResponseCacheMiddleware()
    original = module._response_cache_middleware
    module._response_cache_middleware = cache
    try:
        middleware = ResponseCachingMiddleware()
        alice = MiddlewareContext(path="/me", method="GET", payload={"client": "alice"})
        middleware.before(alice)
        alice.response = {"user": "alice", "balance": 100}
        middleware.after(alice)

        bob = MiddlewareContext(path="/me", method="GET", payload={"client": "bob"})
        middleware.before(bob)
        assert bob.state["cache_status"] == "miss"
        assert bob.response is None

        again = MiddlewareContext(path="/me", method="GET", payload={"client": "alice"})
        middleware.before(again)
        assert again.response == {"user": "alice", "balance": 100}

        token_a = MiddlewareContext(path="/me", method="GET", payload={"token": "secret-a"})
        token_b = MiddlewareContext(path="/me", method="GET", payload={"token": "secret-b"})
        middleware.before(token_a)
        token_a.response = {"principal": "a"}
        middleware.after(token_a)
        middleware.before(token_b)
        assert token_b.state["cache_status"] == "miss"
        assert all("secret-a" not in key for key in cache._entries)
    finally:
        module._response_cache_middleware = original


def test_entries_expire_by_default(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_RESPONSE_CACHE_TTL_SECONDS", "60")
    cache = ResponseCacheMiddleware()
    entry = cache.after_response(CacheContext(method="GET", path="/x", body=1, status_code=200))
    assert entry.expires_at is not None
    assert entry.expires_at - entry.created_at == timedelta(seconds=60)


def test_entry_count_is_bounded_with_least_recently_used_eviction():
    cache = ResponseCacheMiddleware(max_entries=3)
    for i in range(5):
        cache.after_response(CacheContext(method="GET", path="/item", query_params={"q": i}, body=i, status_code=200))
    assert cache.stats()["size"] == 3
    assert cache.stats()["evictions"] == 2
    assert cache.before_request(CacheContext(method="GET", path="/item", query_params={"q": 0})) is None
    assert cache.before_request(CacheContext(method="GET", path="/item", query_params={"q": 4})).body == 4


def test_expired_entries_are_evicted_before_live_ones():
    cache = ResponseCacheMiddleware(max_entries=2)
    stale = cache.after_response(CacheContext(method="GET", path="/a", body="a", status_code=200))
    cache._entries[stale.key] = replace(stale, expires_at=stale.created_at)
    cache.after_response(CacheContext(method="GET", path="/b", body="b", status_code=200))
    cache.after_response(CacheContext(method="GET", path="/c", body="c", status_code=200))
    assert cache.stats()["expirations"] == 1 and cache.stats()["evictions"] == 0
    assert cache.before_request(CacheContext(method="GET", path="/b")).body == "b"


def test_invalidate_by_path_covers_every_scope():
    cache = ResponseCacheMiddleware()
    for scope in ("alice", "bob", None):
        cache.after_response(CacheContext(method="GET", path="/me", scope=scope, body=scope, status_code=200))
    assert cache.invalidate(path="/me") == 3


def test_concurrent_reads_and_writes_stay_within_the_bound():
    import threading

    cache = ResponseCacheMiddleware(max_entries=50)

    def worker(n):
        for i in range(300):
            context = CacheContext(method="GET", path="/p", query_params={"i": i % 80}, scope=str(n), status_code=200, body=i)
            cache.after_response(context)
            cache.before_request(context)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert cache.stats()["size"] <= 50
