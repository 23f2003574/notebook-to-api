"""Scheduler reservations must stay consistent under re-planning, rebalancing and concurrency."""

import threading

import pytest

from backend.cluster.distributed_scheduler import DistributedScheduler
from backend.cluster.worker_discovery import WorkerDiscoveryService
from backend.cluster.worker_registry import WorkerMetadata, WorkerRegistry


def build(workers=("w1", "w2")):
    registry = WorkerRegistry()
    for worker in workers:
        registry.register(worker, ["cpu"], WorkerMetadata(hostname=worker, region="r", version="1"))
    discovery = WorkerDiscoveryService(registry, stale_after_seconds=30.0)
    discovery.discover()
    return DistributedScheduler(discovery), discovery, registry


def test_rescheduling_a_reserved_job_drops_the_stale_reservation():
    scheduler, discovery, _ = build()
    first = scheduler.schedule("job", "cpu", policy="affinity", affinity_worker_id="w1")
    assert first.decision.worker_id == "w1" and scheduler.reserve("job")
    second = scheduler.schedule("job", "cpu", policy="affinity", affinity_worker_id="w2")
    assert second.decision.worker_id == "w2"
    assert scheduler.stats()["reservations_active"] == 0
    assert scheduler.reserve("job") is True
    assert scheduler._reservations == {"job": "w2"}


def test_rebalance_does_not_resurrect_a_reservation_released_mid_flight(monkeypatch):
    scheduler, discovery, registry = build()
    scheduler.schedule("job", "cpu", policy="affinity", affinity_worker_id="w1")
    scheduler.reserve("job")
    registry.set_status("w1", "offline")
    discovery.discover()
    real = scheduler._effective_load

    def release_while_computing(worker_id):
        scheduler.release("job")
        return real(worker_id)

    monkeypatch.setattr(scheduler, "_effective_load", release_while_computing)
    scheduler.rebalance()
    assert "job" not in scheduler._reservations


def test_plan_and_affinity_tables_are_bounded_but_reserved_jobs_survive(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_SCHEDULER_PLANS_MAX", "5")
    scheduler, _, _ = build()
    scheduler.schedule("pinned", "cpu", affinity_worker_id="w1")
    scheduler.reserve("pinned")
    for index in range(50):
        scheduler.schedule(f"j{index}", "cpu", affinity_worker_id="w2")
    assert len(scheduler._plans) <= 6
    assert len(scheduler._affinity) <= 6
    assert scheduler.get_plan("pinned") is not None
    assert scheduler.get_plan("j49") is not None
    assert scheduler.get_plan("j0") is None


def test_capacity_reports_survive_concurrent_reservations():
    scheduler, _, _ = build()
    for index in range(200):
        scheduler.schedule(f"j{index}", "cpu")
    errors = []

    def reserve_all():
        try:
            for index in range(200):
                scheduler.reserve(f"j{index}")
                scheduler.release(f"j{index}")
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(exc)

    def report():
        try:
            for _ in range(300):
                scheduler.capacity_report(capability="cpu")
                scheduler.rebalance()
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(exc)

    threads = [threading.Thread(target=reserve_all) for _ in range(3)] + [
        threading.Thread(target=report) for _ in range(3)
    ]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
