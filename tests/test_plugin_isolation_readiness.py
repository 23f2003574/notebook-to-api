"""The plugin sandbox reports a control as verified only after a real strict child was seen to be confined."""
import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.plugins import plugin_sandbox as ps
from backend.runtime import isolated_execution as ie

GOOD = {"ran": True, "uid": 100123, "euid": 100123, "caps": 0, "read_inside": True, "read_outside": False,
        "write_outside": False, "socket": False}


def _host(monkeypatch, probe=None, landlock=True, seccomp=True):
    probes = []
    monkeypatch.setattr(ie, "landlock_available", lambda: landlock)
    monkeypatch.setattr(ie, "verified_network_status", lambda: {"seccomp_available": seccomp})
    monkeypatch.setattr(ps, "run_isolation_probe", lambda: probes.append(1) or dict(probe or GOOD))
    monkeypatch.setattr(ps, "_PROBE_CACHE", {"key": None, "at": 0.0, "result": None})
    return probes


def _box(strict=True):
    box = ps.PluginSandbox()
    box.create("p", ps.SandboxPolicy(require_isolation=strict))
    return box


def test_every_control_is_verified_only_through_the_probe(monkeypatch):
    _host(monkeypatch)
    report = _box().isolation_report()
    assert report["ready"] and report["degraded"] == []
    assert all(c == {"state": "verified", "verified": True, "available": True} for c in report["controls"].values())


@pytest.mark.parametrize("change,control", [({"read_outside": True}, "filesystem"), ({"write_outside": True}, "filesystem"),
                                            ({"read_inside": False}, "filesystem"), ({"socket": True}, "network"),
                                            ({"uid": 0, "euid": 0}, "identity"), ({"caps": 1 << 7}, "identity")])
def test_a_control_the_probe_saw_failing_degrades_strict_sandboxes(monkeypatch, change, control):
    _host(monkeypatch, {**GOOD, **change})
    report = _box().isolation_report()
    assert not report["ready"] and report["degraded"] == [control]
    assert report["controls"][control]["state"] == "failed"


@pytest.mark.parametrize("reason", ["unavailable", "failed"])
def test_a_probe_that_cannot_run_verifies_nothing(monkeypatch, reason):
    _host(monkeypatch, {"ran": False, "reason": reason}, landlock=False)
    report = _box().isolation_report()
    assert not report["ready"] and report["degraded"] == ["filesystem", "network", "identity"]
    assert {c["state"] for c in report["controls"].values()} == {reason}
    assert report["controls"]["filesystem"]["available"] is False


def test_optional_isolation_reports_but_does_not_fail_readiness(monkeypatch):
    _host(monkeypatch, {"ran": False, "reason": "unavailable"})
    report = _box(False).isolation_report()
    assert report["ready"] and report["degraded"] == [] and report["strict_sandboxes"] == 0
    assert report["controls"]["filesystem"]["state"] == "unavailable"


def test_destroyed_strict_sandbox_no_longer_counts(monkeypatch):
    _host(monkeypatch, {**GOOD, "read_outside": True})
    box = _box()
    assert not box.isolation_report()["ready"]
    box.destroy("p")
    assert box.isolation_report()["ready"]


def test_the_probe_result_expires_and_a_changed_identity_or_directory_is_never_served_stale(monkeypatch, tmp_path):
    probes = _host(monkeypatch)
    box = _box()
    box.isolation_report()
    box.isolation_report()
    assert len(probes) == 1  # cached within the TTL
    monkeypatch.chdir(tmp_path)
    box.isolation_report()
    assert len(probes) == 2  # a different working directory is a different key
    monkeypatch.setattr(os, "getuid", lambda: 4242)
    box.isolation_report()
    assert len(probes) == 3  # and so is a different identity
    monkeypatch.setenv("NOTEBOOK_API_PLUGIN_PROBE_TTL_SECONDS", "0")
    box.isolation_report()
    box.isolation_report()
    assert len(probes) == 5  # TTL 0: always fresh
    box.isolation_report(refresh=True)
    assert len(probes) == 6


def test_the_endpoint_is_503_when_degraded_and_leaks_nothing_host_specific(monkeypatch):
    _host(monkeypatch, {**GOOD, "read_outside": True})
    app = FastAPI()
    app.include_router(ps.router)
    box = _box()
    app.dependency_overrides[ps.get_plugin_sandbox] = lambda: box
    client = TestClient(app)
    response = client.get("/plugins/sandbox/isolation")
    assert response.status_code == 503 and response.json()["detail"]["degraded"] == ["filesystem"]
    assert set(response.json()["detail"]) == {"ready", "state", "degraded", "strict_sandboxes", "controls"}
    assert "canary" not in response.text and "n2a-probe" not in response.text
    _host(monkeypatch)
    assert client.get("/plugins/sandbox/isolation").status_code == 200
    assert client.get("/plugins/sandbox").json()["max_concurrent"] >= 1


def test_the_real_probe_runs_through_the_plugin_child_and_leaves_nothing_behind(monkeypatch):
    import glob
    import tempfile
    before = set(glob.glob(os.path.join(tempfile.gettempdir(), "n2a-probe-*")))
    result = ps.run_isolation_probe()
    assert set(glob.glob(os.path.join(tempfile.gettempdir(), "n2a-probe-*"))) == before
    assert result["ran"] in (True, False) and set(result) <= {"ran", "reason", "uid", "euid", "caps", "read_inside",
                                                                 "read_outside", "write_outside", "socket"}
    if result["ran"]:  # where the host can run a strict child, the canary outside the policy must not be reachable
        assert not result["read_outside"] and not result["write_outside"] and result["read_inside"]
