"""Operator isolation must survive heartbeats, and unreadable probes must not read as healthy."""

import pytest

from backend.cluster.worker_discovery import WorkerDiscoveryService
from backend.cluster.worker_health import UNHEALTHY, WorkerHealthManager
from backend.cluster.worker_registry import WorkerMetadata, WorkerRegistry

GOOD = {"cpu_percent": 10.0, "memory_percent": 10.0, "disk_percent": 10.0, "network_latency_ms": 5.0}


@pytest.fixture
def manager():
    registry = WorkerRegistry()
    registry.register("w1", ["cpu"], WorkerMetadata(hostname="h", region="r", version="1"))
    discovery = WorkerDiscoveryService(registry, stale_after_seconds=30.0)
    return WorkerHealthManager(registry, discovery), discovery


def test_heartbeat_does_not_lift_an_operator_isolation(manager):
    health, discovery = manager
    health.mark_unhealthy("w1", reason="kernel panic suspected")
    report = health.heartbeat("w1", metrics=GOOD)
    assert report.status == UNHEALTHY
    assert report.checks[0].check == "manual" and "kernel panic" in report.checks[0].detail
    assert discovery.get_health("w1") == UNHEALTHY


def test_recover_is_the_only_way_out_of_isolation(manager):
    health, discovery = manager
    health.mark_unhealthy("w1")
    assert health.check("w1", metrics=GOOD).status == UNHEALTHY
    assert health.recover("w1", metrics=GOOD).status == "healthy"
    assert health.heartbeat("w1", metrics=GOOD).status == "healthy"
    assert discovery.get_health("w1") == "healthy"


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), "90", None, True, [95]])
def test_unreadable_metric_fails_the_probe_instead_of_passing(manager, bad):
    health, _ = manager
    report = health.check("w1", metrics={**GOOD, "cpu_percent": bad})
    cpu = next(check for check in report.checks if check.check == "cpu")
    assert cpu.passed is False
    assert report.status == UNHEALTHY


def test_absent_metrics_still_default_to_a_passing_probe(manager):
    health, _ = manager
    assert health.check("w1", metrics={}).checks[0].passed is True
