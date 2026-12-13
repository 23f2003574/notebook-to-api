import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.cluster.job_dispatcher import DistributedJobDispatcher
from backend.cluster.worker_discovery import WorkerDiscoveryService
from backend.cluster.worker_registry import (
    WorkerMetadata,
    WorkerNode,
    WorkerRegistry,
    get_worker_dispatcher,
    get_worker_registry,
    router as worker_registry_router,
)


def make_metadata(hostname: str = "node-a.local") -> WorkerMetadata:
    return WorkerMetadata(hostname=hostname, region="us-east-1", version="1.0.0", tags=("gpu",))


@pytest.fixture
def registry() -> WorkerRegistry:
    return WorkerRegistry()


@pytest.fixture
def dispatcher(registry: WorkerRegistry) -> DistributedJobDispatcher:
    return DistributedJobDispatcher(WorkerDiscoveryService(registry))


@pytest.fixture
def client(registry: WorkerRegistry, dispatcher: DistributedJobDispatcher) -> TestClient:
    app = FastAPI()
    app.include_router(worker_registry_router)
    app.dependency_overrides[get_worker_registry] = lambda: registry
    app.dependency_overrides[get_worker_dispatcher] = lambda: dispatcher
    return TestClient(app)


def test_register_creates_worker(registry: WorkerRegistry):
    node = registry.register("worker-1", ["parse", "export"], make_metadata())

    assert isinstance(node, WorkerNode)
    assert node.worker_id == "worker-1"
    assert node.capabilities == ("parse", "export")
    assert node.status == "online"


def test_register_rejects_empty_worker_id(registry: WorkerRegistry):
    with pytest.raises(ValueError):
        registry.register("", ["parse"], make_metadata())


def test_register_rejects_invalid_status(registry: WorkerRegistry):
    with pytest.raises(ValueError):
        registry.register("worker-1", ["parse"], make_metadata(), status="hibernating")


def test_register_overwrites_existing_worker_and_reindexes(registry: WorkerRegistry):
    registry.register("worker-1", ["parse"], make_metadata())
    registry.register("worker-1", ["export"], make_metadata())

    assert registry.list_workers(capability="parse") == []
    assert len(registry.list_workers(capability="export")) == 1


def test_get_returns_registered_worker(registry: WorkerRegistry):
    registry.register("worker-1", ["parse"], make_metadata())

    node = registry.get("worker-1")

    assert node is not None
    assert node.worker_id == "worker-1"


def test_get_returns_none_for_missing_worker(registry: WorkerRegistry):
    assert registry.get("does-not-exist") is None


def test_list_workers_returns_sorted_by_id(registry: WorkerRegistry):
    registry.register("worker-b", ["parse"], make_metadata())
    registry.register("worker-a", ["parse"], make_metadata())

    workers = registry.list_workers()

    assert [worker.worker_id for worker in workers] == ["worker-a", "worker-b"]


def test_list_workers_filters_by_status(registry: WorkerRegistry):
    registry.register("worker-1", ["parse"], make_metadata())
    registry.register("worker-2", ["parse"], make_metadata(), status="draining")

    online = registry.list_workers(status="online")

    assert [worker.worker_id for worker in online] == ["worker-1"]


def test_list_workers_filters_by_capability(registry: WorkerRegistry):
    registry.register("worker-1", ["parse"], make_metadata())
    registry.register("worker-2", ["export"], make_metadata())

    parsers = registry.list_workers(capability="parse")

    assert [worker.worker_id for worker in parsers] == ["worker-1"]


def test_unregister_removes_worker(registry: WorkerRegistry):
    registry.register("worker-1", ["parse"], make_metadata())

    removed = registry.unregister("worker-1")

    assert removed is True
    assert registry.get("worker-1") is None
    assert registry.list_workers(capability="parse") == []


def test_unregister_missing_worker_returns_false(registry: WorkerRegistry):
    assert registry.unregister("does-not-exist") is False


def test_set_status_updates_worker(registry: WorkerRegistry):
    registry.register("worker-1", ["parse"], make_metadata())

    node = registry.set_status("worker-1", "draining")

    assert node.status == "draining"


def test_set_status_missing_worker_raises(registry: WorkerRegistry):
    with pytest.raises(KeyError):
        registry.set_status("does-not-exist", "draining")


def test_api_register_worker(client: TestClient):
    response = client.post(
        "/cluster/workers",
        json={
            "worker_id": "worker-1",
            "capabilities": ["parse", "export"],
            "metadata": {"hostname": "node-a.local", "region": "us-east-1", "version": "1.0.0"},
        },
    )

    assert response.status_code == 200
    assert response.json()["worker_id"] == "worker-1"


def test_api_register_worker_missing_field_returns_422(client: TestClient):
    response = client.post("/cluster/workers", json={"capabilities": ["parse"]})

    assert response.status_code == 422


def test_api_list_workers(client: TestClient, registry: WorkerRegistry):
    registry.register("worker-1", ["parse"], make_metadata())

    response = client.get("/cluster/workers")

    assert response.status_code == 200
    assert len(response.json()) == 1


def test_api_get_worker(client: TestClient, registry: WorkerRegistry):
    registry.register("worker-1", ["parse"], make_metadata())

    response = client.get("/cluster/workers/worker-1")

    assert response.status_code == 200
    assert response.json()["worker_id"] == "worker-1"


def test_api_get_worker_not_found(client: TestClient):
    response = client.get("/cluster/workers/does-not-exist")

    assert response.status_code == 404


def test_api_delete_worker(client: TestClient, registry: WorkerRegistry):
    registry.register("worker-1", ["parse"], make_metadata())

    response = client.delete("/cluster/workers/worker-1")

    assert response.status_code == 200
    assert registry.get("worker-1") is None


def test_api_delete_worker_not_found(client: TestClient):
    response = client.delete("/cluster/workers/does-not-exist")

    assert response.status_code == 404


# --- removing a worker never strands its jobs ---

import threading

from backend.cluster.job_dispatcher import DispatchRequest, WorkerHasJobsError


def test_api_delete_worker_with_jobs_is_409_and_keeps_the_worker(
    client: TestClient, registry: WorkerRegistry, dispatcher: DistributedJobDispatcher
):
    registry.register("worker-1", ["parse"], make_metadata())
    dispatcher.dispatch(DispatchRequest(job_id="j1", capability="parse"))

    response = client.delete("/cluster/workers/worker-1")

    assert response.status_code == 409
    assert response.json()["detail"]["job_ids"] == ["j1"]
    assert registry.get("worker-1") is not None
    assert dispatcher.get_dispatch("j1").worker_id == "worker-1"


def test_api_delete_worker_with_reassign_moves_jobs_to_another_worker(
    client: TestClient, registry: WorkerRegistry, dispatcher: DistributedJobDispatcher
):
    registry.register("worker-1", ["parse"], make_metadata())
    dispatcher.dispatch(DispatchRequest(job_id="j1", capability="parse"))
    registry.register("worker-2", ["parse"], make_metadata("node-b.local"))

    response = client.delete("/cluster/workers/worker-1?reassign=true")

    assert response.status_code == 200
    assert response.json()["reassigned"][0]["worker_id"] == "worker-2"
    assert registry.get("worker-1") is None
    assert dispatcher.get_dispatch("j1").worker_id == "worker-2"
    assert dispatcher.jobs_on_worker("worker-2") == ["j1"]
    assert dispatcher._discovery.get_load("worker-2") == 1
    assert dispatcher._discovery.get_load("worker-1") == 0


def test_reassign_without_another_worker_requeues_even_past_the_queue_limit(registry: WorkerRegistry):
    dispatcher = DistributedJobDispatcher(WorkerDiscoveryService(registry), max_queue_depth=1)
    registry.register("worker-1", ["parse"], make_metadata())
    dispatcher.dispatch(DispatchRequest(job_id="j1", capability="parse"))
    dispatcher.dispatch(DispatchRequest(job_id="j2", capability="parse"))
    registry.register("worker-9", ["other"], make_metadata())

    outcome = dispatcher.remove_worker("worker-1", reassign=True)

    assert outcome["removed"] is True
    assert [entry["status"] for entry in outcome["reassigned"]] == ["queued", "queued"]
    assert {entry["job_id"] for entry in dispatcher.queue_status()} == {"j1", "j2"}
    assert "was removed" in dispatcher.get_dispatch("j1").reason


def test_a_worker_without_jobs_is_removed_directly(registry: WorkerRegistry, dispatcher: DistributedJobDispatcher):
    registry.register("worker-1", ["parse"], make_metadata())

    assert dispatcher.remove_worker("worker-1") == {"worker_id": "worker-1", "removed": True, "reassigned": []}
    assert dispatcher.remove_worker("worker-1")["removed"] is False


def test_released_and_cancelled_jobs_do_not_block_removal(
    registry: WorkerRegistry, dispatcher: DistributedJobDispatcher
):
    registry.register("worker-1", ["parse"], make_metadata())
    dispatcher.dispatch(DispatchRequest(job_id="done", capability="parse"))
    dispatcher.dispatch(DispatchRequest(job_id="gone", capability="parse"))
    dispatcher.release("done")
    dispatcher.cancel("gone")

    assert dispatcher.remove_worker("worker-1")["removed"] is True


def test_an_offline_worker_can_be_removed_with_its_jobs_reassigned(
    registry: WorkerRegistry, dispatcher: DistributedJobDispatcher
):
    registry.register("worker-1", ["parse"], make_metadata())
    dispatcher.dispatch(DispatchRequest(job_id="j1", capability="parse"))
    registry.register("worker-2", ["parse"], make_metadata())
    registry.set_status("worker-1", "offline")

    with pytest.raises(WorkerHasJobsError):
        dispatcher.remove_worker("worker-1")
    outcome = dispatcher.remove_worker("worker-1", reassign=True)

    assert outcome["reassigned"][0]["worker_id"] == "worker-2"
    # Reassigning again does not move or double-count anything.
    assert dispatcher.remove_worker("worker-1", reassign=True)["reassigned"] == []
    assert dispatcher._discovery.get_load("worker-2") == 1


def test_concurrent_dispatch_and_removal_never_lands_a_job_on_a_removed_worker(registry: WorkerRegistry):
    for attempt in range(20):
        registry = WorkerRegistry()
        dispatcher = DistributedJobDispatcher(WorkerDiscoveryService(registry))
        registry.register("leaving", ["parse"], make_metadata())
        barrier = threading.Barrier(2)

        def dispatch_many():
            barrier.wait()
            for index in range(50):
                dispatcher.dispatch(DispatchRequest(job_id=f"job-{index}", capability="parse"))

        def remove():
            barrier.wait()
            dispatcher.remove_worker("leaving", reassign=True)

        threads = [threading.Thread(target=dispatch_many), threading.Thread(target=remove)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert registry.get("leaving") is None
        assert dispatcher.jobs_on_worker("leaving") == []
        for index in range(50):
            assert dispatcher.get_dispatch(f"job-{index}").worker_id != "leaving"
