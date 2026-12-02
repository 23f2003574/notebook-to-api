"""A generated app proves its network block before serving and reports the proof (not the configuration) in /ready."""
import os

import pytest
from fastapi.testclient import TestClient

from backend.generator.api_generator import generate_fastapi_code
from tests.test_generator import _register_fake_notebook_module

HEADERS = {"X-API-Key": "notebook-to-api-dev-key"}
pytestmark = pytest.mark.skipif(not hasattr(os, "fork"), reason="POSIX isolation")


def _app(monkeypatch, isolate="1", **env):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_EXECUTION", isolate)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    _register_fake_notebook_module(monkeypatch)
    ns = {"__name__": "generated_app"}
    exec(compile(generate_fastapi_code([{"name": "one", "args": [], "return_type": "int"}]), "<generated>", "exec"), ns)
    ns["notebook_module"].one = lambda: 1
    ns["_PROBE_CACHE"].clear()
    return ns


def _break_filter(ns, how):
    """Make the probe's filter install do nothing (or fail), as a runtime that forbids seccomp would."""
    ns["block_network"] = (lambda environ=None: True) if how == "silent" else (lambda environ=None: False)


def test_a_verified_boundary_lets_the_app_start_and_ready_reports_the_proof(monkeypatch):
    ns = _app(monkeypatch)
    with TestClient(ns["app"]) as client:
        body = client.get("/ready", headers=HEADERS).json()
    assert body["network"]["state"] == "verified" and body["network"]["verified"] is True
    assert body["network"]["checks"]["inet"] == "denied" and body["network"]["checks"]["inet6"] == "denied"
    assert body["network"]["required"] is True


def test_a_filter_that_does_nothing_prevents_startup_when_required(monkeypatch):
    ns = _app(monkeypatch)
    _break_filter(ns, "silent")  # the probe child can still open IPv4 and IPv6 sockets
    with pytest.raises(Exception, match="probe could not prove|could not prove"):
        with TestClient(ns["app"]):
            pass


def test_a_filter_that_cannot_be_installed_prevents_startup_when_required(monkeypatch):
    ns = _app(monkeypatch)
    _break_filter(ns, "refused")
    with pytest.raises(Exception, match="prove|installed"):
        with TestClient(ns["app"]):
            pass


def test_missing_seccomp_support_is_reported_honestly(monkeypatch):
    ns = _app(monkeypatch)
    ns["_SECCOMP_ARCH"].clear()
    with pytest.raises(Exception, match="unavailable"):
        with TestClient(ns["app"]):
            pass


def test_ready_is_503_when_the_boundary_is_required_but_unproven(monkeypatch):
    ns = _app(monkeypatch)
    _break_filter(ns, "silent")
    r = TestClient(ns["app"]).get("/ready", headers=HEADERS)  # no lifespan: only readiness can refuse
    assert r.status_code == 503 and r.json()["reason"] == "network_block_not_verified"
    assert r.json()["network"]["state"] == "failed" and r.json()["network"]["verified"] is False


def test_an_unverified_boundary_is_never_reported_as_enforced(monkeypatch):
    ns = _app(monkeypatch, NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK="0")
    _break_filter(ns, "silent")
    with TestClient(ns["app"]) as client:  # not required: the app starts, but says exactly what is true
        net = client.get("/ready", headers=HEADERS).json()["network"]
    assert net["state"] == "failed" and net["verified"] is False and "still allowed" in net["detail"]


def test_the_explicit_networking_opt_out_is_represented_as_allowed(monkeypatch):
    ns = _app(monkeypatch, NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK="0", NOTEBOOK_API_ISOLATE_ALLOW_NETWORK="1")
    with TestClient(ns["app"]) as client:
        net = client.get("/ready", headers=HEADERS).json()["network"]
    assert net["state"] == "allowed" and net["verified"] is False and net["required"] is False


def test_without_isolation_nothing_is_claimed(monkeypatch):
    ns = _app(monkeypatch, isolate="0")
    with TestClient(ns["app"]) as client:
        body = client.get("/ready", headers=HEADERS).json()
    assert body["network"] == {"state": "not_isolated", "verified": False, "required": False}
    assert body["isolation"]["state"] == "disabled"


def test_ready_does_not_expose_internal_paths_or_environment(monkeypatch):
    ns = _app(monkeypatch)
    with TestClient(ns["app"]) as client:
        text = client.get("/ready", headers=HEADERS).text
    assert "/home" not in text and "/tmp" not in text and "NOTEBOOK_API_KEY" not in text
