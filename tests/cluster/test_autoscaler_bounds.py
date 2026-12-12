"""Manual scaling must respect max_workers and never remove workers that hold jobs."""

import pytest

from backend.cluster.auto_scaling import AutoScalingEngine, ScalingPolicy
from backend.cluster.distributed_scheduler import DistributedScheduler
from backend.cluster.worker_discovery import WorkerDiscoveryService
from backend.cluster.worker_registry import WorkerMetadata, WorkerRegistry


def build(workers=(), **policy):
    registry = WorkerRegistry()
    for worker in workers:
        registry.register(worker, ["cpu"], WorkerMetadata(hostname=worker, region="r", version="1"))
    discovery = WorkerDiscoveryService(registry, stale_after_seconds=30.0)
    discovery.discover()
    engine = AutoScalingEngine(registry, discovery, DistributedScheduler(discovery), policy=ScalingPolicy(**policy))
    return engine, registry, discovery


def test_manual_scale_up_is_capped_at_max_workers():
    engine, registry, _ = build(["w1"], max_workers=3)
    decision = engine.scale_up("cpu", 1000)
    assert decision.worker_delta == 2
    assert "limited to 2 of 1000" in decision.reason
    assert len(registry.list_workers(capability="cpu")) == 3
    again = engine.scale_up("cpu", 5)
    assert again.worker_delta == 0 and again.executed is False
    assert len(registry.list_workers(capability="cpu")) == 3


def test_manual_scale_down_never_removes_workers_that_hold_jobs():
    engine, registry, discovery = build(["w1", "w2", "w3"], min_workers=1)
    discovery.increment_load("w1")
    discovery.increment_load("w3")
    decision = engine.scale_down("cpu", 3)
    assert decision.worker_delta == -1
    assert {worker.worker_id for worker in registry.list_workers()} == {"w1", "w3"}


def test_manual_scale_down_may_drain_idle_workers_and_reports_what_it_did():
    engine, registry, _ = build(["w1", "w2"], min_workers=2)
    decision = engine.scale_down("cpu", 5)
    assert decision.worker_delta == -2
    assert "limited to 2 of 5" in decision.reason
    assert registry.list_workers(capability="cpu") == []


def test_noop_scaling_does_not_start_the_cooldown():
    engine, _, discovery = build(["w1"])
    discovery.increment_load("w1")
    assert engine.scale_down("cpu", 1).executed is False
    assert engine._last_scale_at is None


def test_invalid_counts_are_still_rejected():
    engine, _, _ = build(["w1"])
    with pytest.raises(ValueError):
        engine.scale_up("cpu", 0)
    with pytest.raises(ValueError):
        engine.scale_down("cpu", -1)
