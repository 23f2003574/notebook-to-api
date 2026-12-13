"""Generated export results expire and are bounded by count and total size."""
import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.security import export_service as export_service_module
from backend.security.export_service import SecurityExportService, UnknownExportError
from backend.security.export_store import ExportStore
from backend.security.security_export import SecurityExportService as BundleExportService


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_results_expire_after_the_ttl():
    clock = FakeClock()
    store = ExportStore(max_exports=10, max_bytes=10_000, ttl_seconds=60, clock=clock)
    store.put("a", "A", 1)

    clock.now += 59
    assert store.get("a") == "A"
    clock.now += 2
    assert store.get("a") is None
    assert store.status()["expired"] == 1 and store.status()["retained"] == 0


def test_the_oldest_results_are_evicted_by_count_and_by_bytes():
    store = ExportStore(max_exports=3, max_bytes=100, ttl_seconds=3600)
    for name in "abcd":
        store.put(name, name.upper(), 10)
    assert [store.get(name) for name in "abcd"] == [None, "B", "C", "D"]

    store.put("big", "BIG", 80)
    assert store.get("big") == "BIG"
    assert store.status()["bytes"] <= 100
    assert store.get("b") is None

    store.put("huge", "HUGE", 101)  # larger than the whole budget: not retained
    assert store.get("huge") is None
    assert store.get("big") == "BIG"


def test_concurrent_puts_stay_within_bounds():
    store = ExportStore(max_exports=20, max_bytes=1_000, ttl_seconds=3600)

    def put_many(prefix):
        for index in range(200):
            store.put(f"{prefix}-{index}", index, 7)

    threads = [threading.Thread(target=put_many, args=(prefix,)) for prefix in "wxyz"]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    status = store.status()
    assert status["retained"] == 20
    assert status["bytes"] == 140
    assert status["evicted"] == 780


def test_the_limits_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_SECURITY_EXPORT_MAX", "7")
    monkeypatch.setenv("NOTEBOOK_API_SECURITY_EXPORT_MAX_BYTES", "4096")
    monkeypatch.setenv("NOTEBOOK_API_SECURITY_EXPORT_TTL_SECONDS", "30")

    status = ExportStore().status()

    assert (status["max_exports"], status["max_bytes"], status["ttl_seconds"]) == (7, 4096, 30)


def test_export_service_retains_a_bounded_number_of_results():
    service = SecurityExportService(export_store=ExportStore(max_exports=2, max_bytes=10**6, ttl_seconds=3600))

    results = [service.export_dashboard() for _ in range(4)]

    with pytest.raises(UnknownExportError):
        service.get(results[0].export_id)
    assert service.get(results[3].export_id) is results[3]
    assert service.retention_status()["retained"] == 2


def test_bundle_export_service_retains_a_bounded_number_of_results():
    service = BundleExportService(export_store=ExportStore(max_exports=3, max_bytes=10**6, ttl_seconds=3600))

    service.export_all()
    service.export_all()

    assert service.retention_status()["retained"] == 3


def test_api_returns_404_for_an_expired_export(monkeypatch):
    clock = FakeClock()
    service = SecurityExportService(export_store=ExportStore(max_exports=5, max_bytes=10**6, ttl_seconds=10, clock=clock))
    monkeypatch.setattr(export_service_module, "_security_export_service", service)
    app = FastAPI()
    app.include_router(export_service_module.router)
    client = TestClient(app)

    created = client.post("/security/export", json={"dataset": "sessions", "format": "JSON"}).json()
    assert client.get(f"/security/export/{created['export_id']}").status_code == 200

    clock.now += 11
    assert client.get(f"/security/export/{created['export_id']}").status_code == 404
