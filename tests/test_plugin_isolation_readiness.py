"""The plugin sandbox reports which isolation controls it really has and fails readiness when a required one is missing."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.plugins import plugin_sandbox as ps
from backend.runtime import isolated_execution as ie


def _host(monkeypatch, landlock=True, seccomp=True, verified=True, network_state="verified", uid_state="per_call_user"):
    monkeypatch.setattr(ie, "landlock_available", lambda: landlock)
    monkeypatch.setattr(ie, "verified_network_status", lambda: {"state": network_state if seccomp else "unavailable",
                                                                "seccomp_available": seccomp, "verified": verified and seccomp})
    monkeypatch.setattr(ie, "child_identity_status", lambda: {"state": uid_state, "verified": uid_state == "per_call_user"})


def _box(strict):
    box = ps.PluginSandbox()
    box.create("p", ps.SandboxPolicy(require_isolation=strict))
    return box


def test_fully_enforced_host_is_ready_and_verified_only_when_proven(monkeypatch):
    _host(monkeypatch)
    report = _box(True).isolation_report()
    assert report["ready"] and report["state"] == "ok" and report["degraded"] == []
    assert report["controls"]["network"] == {"state": "verified", "verified": True}
    assert report["controls"]["filesystem"] == {"state": "available", "verified": False}  # available is not proven
    assert report["controls"]["identity"]["verified"] is True


@pytest.mark.parametrize("kwargs,missing", [({"landlock": False}, "filesystem"), ({"seccomp": False}, "network"),
                                            ({"network_state": "failed", "verified": False}, "network")])
def test_missing_required_control_fails_readiness(monkeypatch, kwargs, missing):
    _host(monkeypatch, **kwargs)
    report = _box(True).isolation_report()
    assert not report["ready"] and report["state"] == "degraded" and missing in report["degraded"]


def test_optional_isolation_reports_but_does_not_fail_readiness(monkeypatch):
    _host(monkeypatch, landlock=False, seccomp=False)
    report = _box(False).isolation_report()
    assert report["ready"] and report["degraded"] == [] and report["strict_sandboxes"] == 0
    assert report["controls"]["filesystem"]["state"] == "unavailable"  # still reported honestly


def test_destroyed_strict_sandbox_no_longer_counts(monkeypatch):
    _host(monkeypatch, landlock=False)
    box = _box(True)
    assert not box.isolation_report()["ready"]
    box.destroy("p")
    assert box.isolation_report()["ready"]


def test_endpoint_is_503_with_the_report_when_degraded_and_leaks_nothing_host_specific(monkeypatch):
    _host(monkeypatch, landlock=False)
    box = _box(True)
    app = FastAPI()
    app.include_router(ps.router)
    app.dependency_overrides[ps.get_plugin_sandbox] = lambda: box
    client = TestClient(app)
    response = client.get("/plugins/sandbox/isolation")
    assert response.status_code == 503 and response.json()["detail"]["degraded"] == ["filesystem"]
    assert set(response.json()["detail"]) == {"ready", "state", "degraded", "strict_sandboxes", "controls"}
    _host(monkeypatch)
    assert client.get("/plugins/sandbox/isolation").status_code == 200
    assert client.get("/plugins/sandbox").json()["max_concurrent"] >= 1  # the capacity route is not shadowed
