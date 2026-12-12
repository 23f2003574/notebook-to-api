"""The dispatcher queue and history must stay bounded and report overload explicitly."""

import threading
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.cluster.job_dispatcher import (
    DispatchRequest,
    DispatcherOverloadedError,
    DistributedJobDispatcher,
    get_job_dispatcher,
    router,
)
from backend.cluster.worker_discovery import WorkerDiscoveryService
from backend.cluster.worker_registry import WorkerMetadata, WorkerRegistry


def idle_dispatcher(**kwargs) -> DistributedJobDispatcher:
    """A dispatcher with no workers, so every dispatch queues."""
    return DistributedJobDispatcher(WorkerDiscoveryService(WorkerRegistry(), stale_after_seconds=30.0), **kwargs)


def worker_dispatcher(**kwargs):
    registry = WorkerRegistry()
    registry.register("w1", ["cpu"], WorkerMetadata(hostname="h", region="r", version="1"))
    discovery = WorkerDiscoveryService(registry, stale_after_seconds=30.0)
    discovery.discover()
    return DistributedJobDispatcher(discovery, **kwargs), discovery


def queue(dispatcher, job_id, priority=0):
    return dispatcher.dispatch(DispatchRequest(job_id=job_id, capability="cpu", priority=priority))


def test_full_queue_rejects_new_work_and_counts_it():
    dispatcher = idle_dispatcher(max_queue_depth=3)
    for index in range(3):
        queue(dispatcher, f"j{index}")
    with pytest.raises(DispatcherOverloadedError) as raised:
        queue(dispatcher, "overflow")
    assert (raised.value.depth, raised.value.limit) == (3, 3)
    assert dispatcher.get_dispatch("overflow") is None
    assert dispatcher.get_serialized_task("overflow") is None
    assert dispatcher.stats()["rejected"] == 1
    assert dispatcher.stats()["queue_depth"] == 3


def test_capacity_frees_up_when_queued_jobs_are_cancelled():
    dispatcher = idle_dispatcher(max_queue_depth=2)
    queue(dispatcher, "a")
    queue(dispatcher, "b")
    dispatcher.cancel("a")
    assert queue(dispatcher, "c").status == "queued"
    assert dispatcher.stats()["queue_depth"] == 2


def test_dispatch_to_a_free_worker_is_never_rejected_by_a_full_queue():
    dispatcher, _ = worker_dispatcher(max_queue_depth=1)
    assert queue(dispatcher, "a").status == "dispatched"
    assert queue(dispatcher, "b").status == "dispatched"


def test_queue_order_is_priority_then_arrival_and_survives_removals():
    dispatcher = idle_dispatcher()
    for job_id, priority in [("low1", 0), ("hi1", 9), ("low2", 0), ("mid", 5), ("hi2", 9)]:
        queue(dispatcher, job_id, priority)
    dispatcher.cancel("mid")
    assert [item["job_id"] for item in dispatcher.queue_status()] == ["hi1", "hi2", "low1", "low2"]
    assert [item["position"] for item in dispatcher.queue_status()] == [0, 1, 2, 3]


def test_heap_is_compacted_after_many_removals():
    dispatcher = idle_dispatcher(max_queue_depth=1000)
    for index in range(500):
        queue(dispatcher, f"j{index}")
    for index in range(499):
        dispatcher.cancel(f"j{index}")
    assert len(dispatcher._queue) <= 2 * 1 + 64 + 1
    assert [item["job_id"] for item in dispatcher.queue_status()] == ["j499"]


def test_enqueue_is_not_a_full_resort():
    dispatcher = idle_dispatcher(max_queue_depth=20000)
    start = time.perf_counter()
    for index in range(5000):
        queue(dispatcher, f"j{index}", priority=index % 7)
    assert time.perf_counter() - start < 5.0
    assert dispatcher.stats()["queue_depth"] == 5000


def test_finished_job_history_is_capped_but_active_jobs_are_kept():
    dispatcher, discovery = worker_dispatcher(max_history=3)
    queue(dispatcher, "active")
    for index in range(10):
        queue(dispatcher, f"done{index}")
        dispatcher.release(f"done{index}")
    assert dispatcher.stats()["tracked_jobs"] <= 3 + 1
    assert dispatcher.get_dispatch("active") is not None
    assert dispatcher.get_dispatch("done0") is None
    assert dispatcher.get_dispatch("done9") is not None
    assert discovery.get_load("w1") == 1


def test_concurrent_producers_never_exceed_the_limit():
    dispatcher = idle_dispatcher(max_queue_depth=50)
    accepted, rejected = [], []

    def produce(offset):
        for index in range(40):
            try:
                queue(dispatcher, f"p{offset}-{index}")
                accepted.append(1)
            except DispatcherOverloadedError:
                rejected.append(1)

    threads = [threading.Thread(target=produce, args=(n,)) for n in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(accepted) == 50
    assert len(rejected) == 8 * 40 - 50
    assert dispatcher.stats()["queue_depth"] == 50
    assert dispatcher.stats()["rejected"] == len(rejected)


def test_http_overload_is_503_with_retry_after_and_stats_are_exposed():
    dispatcher = idle_dispatcher(max_queue_depth=1)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_job_dispatcher] = lambda: dispatcher
    client = TestClient(app)
    assert client.post("/cluster/dispatch", json={"job_id": "a", "capability": "cpu"}).status_code == 200
    response = client.post("/cluster/dispatch", json={"job_id": "b", "capability": "cpu"})
    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"
    assert response.json()["queue_limit"] == 1
    stats = client.get("/cluster/dispatch/stats").json()
    assert stats["queue_depth"] == 1 and stats["rejected"] == 1
