"""Concurrent submits, failed dispatches and queued completions must not leak placement state."""

import threading

import pytest

from backend.cluster.distributed_scheduler import DistributedScheduler
from backend.cluster.execution_coordinator import ExecutionCoordinator
from backend.cluster.job_dispatcher import DistributedJobDispatcher
from backend.cluster.worker_discovery import WorkerDiscoveryService
from backend.cluster.worker_registry import WorkerMetadata, WorkerRegistry


def build(with_worker=True):
    registry = WorkerRegistry()
    if with_worker:
        registry.register("w1", ["cpu"], WorkerMetadata(hostname="h", region="r", version="1"))
    discovery = WorkerDiscoveryService(registry, stale_after_seconds=30.0)
    discovery.discover()
    dispatcher = DistributedJobDispatcher(discovery)
    scheduler = DistributedScheduler(discovery)
    return ExecutionCoordinator(dispatcher, scheduler=scheduler), dispatcher, scheduler, discovery


def test_concurrent_submits_of_one_job_dispatch_it_once():
    coordinator, dispatcher, _, discovery = build()
    barrier = threading.Barrier(8)
    outcomes = []

    def submit():
        barrier.wait()
        try:
            coordinator.submit("job", "cpu")
            outcomes.append("ok")
        except ValueError:
            outcomes.append("rejected")

    threads = [threading.Thread(target=submit) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert outcomes.count("ok") == 1
    assert discovery.get_load("w1") == 1


def test_a_failing_dispatch_releases_the_scheduler_reservation_and_claim(monkeypatch):
    coordinator, dispatcher, scheduler, _ = build()

    def boom(*args, **kwargs):
        raise RuntimeError("dispatch backend down")

    monkeypatch.setattr(dispatcher, "dispatch", boom)
    with pytest.raises(RuntimeError):
        coordinator.submit("job", "cpu")
    assert scheduler.stats()["reservations_active"] == 0
    monkeypatch.undo()
    assert coordinator.submit("job", "cpu").state == "assigned"


def test_completing_a_queued_execution_removes_it_from_the_dispatch_queue():
    coordinator, dispatcher, _, _ = build(with_worker=False)
    assert coordinator.submit("job", "cpu").state == "queued"
    assert dispatcher.stats()["queue_depth"] == 1
    coordinator.complete("job", success=False, error="gave up")
    assert dispatcher.stats()["queue_depth"] == 0
    assert dispatcher.get_serialized_task("job") is not None, "history stays available for retry"


def test_finished_sessions_are_evicted_beyond_the_cap_but_active_ones_are_kept(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_COORDINATOR_SESSIONS_MAX", "3")
    coordinator, _, _, _ = build()
    coordinator.submit("active", "cpu")
    for index in range(10):
        coordinator.submit(f"done{index}", "cpu")
        coordinator.complete(f"done{index}")
    assert coordinator.get_session("active") is not None
    assert len(coordinator.list_executions()) <= 3
    assert coordinator.get_session("done9") is not None
