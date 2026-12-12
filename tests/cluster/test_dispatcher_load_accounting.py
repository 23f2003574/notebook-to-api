"""Worker load must stay exact across duplicate dispatches and repeated releases."""

import pytest

from backend.cluster.job_dispatcher import DispatchRequest, DistributedJobDispatcher
from backend.cluster.worker_discovery import WorkerDiscoveryService
from backend.cluster.worker_registry import WorkerMetadata, WorkerRegistry


@pytest.fixture
def setup():
    registry = WorkerRegistry()
    registry.register("w1", ["cpu"], WorkerMetadata(hostname="h", region="r", version="1"))
    discovery = WorkerDiscoveryService(registry, stale_after_seconds=30.0)
    discovery.discover()
    return DistributedJobDispatcher(discovery), discovery


def request(job_id: str) -> DispatchRequest:
    return DispatchRequest(job_id=job_id, capability="cpu")


def test_dispatching_a_job_that_holds_a_slot_is_refused_without_leaking_load(setup):
    dispatcher, discovery = setup
    dispatcher.dispatch(request("a"))
    assert discovery.get_load("w1") == 1
    with pytest.raises(ValueError, match="already holds a worker slot"):
        dispatcher.dispatch(request("a"))
    assert discovery.get_load("w1") == 1
    assert dispatcher.release("a") is True
    assert discovery.get_load("w1") == 0


def test_release_is_idempotent_and_cannot_free_another_jobs_slot(setup):
    dispatcher, discovery = setup
    dispatcher.dispatch(request("a"))
    dispatcher.dispatch(request("b"))
    assert discovery.get_load("w1") == 2
    assert dispatcher.release("a") is True
    assert dispatcher.release("a") is False
    assert discovery.get_load("w1") == 1, "b's slot must survive a repeated release of a"


def test_cancel_after_release_does_not_double_decrement(setup):
    dispatcher, discovery = setup
    dispatcher.dispatch(request("a"))
    dispatcher.dispatch(request("b"))
    dispatcher.release("a")
    assert dispatcher.cancel("a") is True
    assert discovery.get_load("w1") == 1


def test_reassign_after_release_does_not_steal_a_slot(setup):
    dispatcher, discovery = setup
    dispatcher.dispatch(request("a"))
    dispatcher.dispatch(request("b"))
    dispatcher.release("a")
    dispatcher.reassign("a")
    assert discovery.get_load("w1") == 2


def test_a_finished_job_can_be_dispatched_again(setup):
    dispatcher, discovery = setup
    dispatcher.dispatch(request("a"))
    dispatcher.release("a")
    dispatcher.dispatch(request("a"))
    assert discovery.get_load("w1") == 1


def test_redispatching_a_queued_job_does_not_duplicate_its_queue_entry():
    registry = WorkerRegistry()
    dispatcher = DistributedJobDispatcher(WorkerDiscoveryService(registry, stale_after_seconds=30.0))
    dispatcher.dispatch(request("a"))
    dispatcher.dispatch(request("a"))
    assert [item["job_id"] for item in dispatcher.queue_status()] == ["a"]


def test_invalid_policy_leaves_no_state_behind(setup):
    dispatcher, _ = setup
    with pytest.raises(ValueError):
        dispatcher.dispatch(DispatchRequest(job_id="x", capability="cpu", policy="bogus"))
    assert dispatcher.get_dispatch("x") is None
    assert dispatcher.get_serialized_task("x") is None
    assert dispatcher._requests == {}
