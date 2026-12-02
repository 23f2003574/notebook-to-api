"""Health and metrics report a proven network boundary, not just the presence of seccomp."""
import sys

import pytest

from backend import auth_metrics
from backend.runtime import isolated_execution as iso

linux_seccomp = pytest.mark.skipif(not iso.network_status()["seccomp_available"] or not sys.platform.startswith("linux"),
                                   reason="needs seccomp on x86_64 or aarch64 Linux")


@pytest.fixture(autouse=True)
def fresh_cache():
    iso._PROBE_CACHE.clear()
    yield
    iso._PROBE_CACHE.clear()


@linux_seccomp
def test_the_probe_proves_the_filter_in_a_real_child():
    proof = iso.verify_network_isolation({})
    assert proof["state"] == "verified"
    assert proof["checks"]["inet"] == proof["checks"]["inet6"] == proof["checks"]["unix"] == "denied"
    assert iso.verified_network_status({})["state"] == "verified" and iso.verified_network_status({})["verified"] is True


@linux_seccomp
@pytest.mark.parametrize("family", ["inet", "inet6", "unix"])
def test_a_probe_that_can_open_a_socket_fails_verification(monkeypatch, family):
    import socket

    if family == "inet6":
        try:
            socket.socket(socket.AF_INET6).close()
        except OSError:
            pytest.skip("this host has no IPv6 sockets, so there is nothing for the probe to find open")
    real = iso._PROBE_FAMILIES
    monkeypatch.setattr(iso, "block_network", lambda environ=None: True)  # claims success but installs nothing
    status = iso.verify_network_isolation({}, force=True)
    assert status["state"] == "failed" and status["checks"][family] == "open"
    assert "still allowed" in status["detail"] and iso._PROBE_FAMILIES is real


@linux_seccomp
def test_a_filter_that_cannot_be_installed_is_not_reported_as_enforced(monkeypatch):
    monkeypatch.setattr(iso, "block_network", lambda environ=None: False)
    status = iso.verified_network_status({})
    assert status["state"] == "failed" and status["verified"] is False and "could not be installed" in status["detail"]


@linux_seccomp
def test_required_mode_refuses_startup_and_execution_after_a_failed_probe(monkeypatch):
    monkeypatch.setattr(iso, "block_network", lambda environ=None: True)
    env = {"NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK": "1"}
    with pytest.raises(iso.IsolatedExecutionError, match="could not prove"):
        iso.check_isolation_for_startup(env)
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK", "1")
    ran = []
    with pytest.raises(iso.IsolatedExecutionError, match="probe showed"):
        iso.run_isolated(lambda: ran.append(1), timeout=30)
    assert not ran


@linux_seccomp
def test_the_result_is_cached(monkeypatch):
    first = iso.verify_network_isolation({})
    monkeypatch.setattr(iso, "_context", lambda: (_ for _ in ()).throw(AssertionError("probed twice")))
    assert iso.verify_network_isolation({}) is first


def test_optout_and_unavailable_hosts_are_reported_as_such(monkeypatch):
    assert iso.verified_network_status({"NOTEBOOK_API_ISOLATE_ALLOW_NETWORK": "1"})["state"] == "allowed"
    monkeypatch.setattr(iso, "_SECCOMP_ARCH", {})
    status = iso.verified_network_status({})
    assert status["state"] == "unavailable" and status["verified"] is False


def test_metrics_and_health_expose_only_the_verified_flag_and_fixed_labels(monkeypatch):
    monkeypatch.setattr(iso, "verified_network_status", lambda environ=None: {"verified": False, "state": "failed"})
    text = auth_metrics.prometheus_text()
    assert "notebook_to_api_dashboard_network_isolation_verified 0" in text
    monkeypatch.setattr(iso, "verified_network_status", lambda environ=None: {"verified": True, "state": "verified"})
    assert "notebook_to_api_dashboard_network_isolation_verified 1" in auth_metrics.prometheus_text()
    assert set(iso._PROBE_FAMILIES) == {("inet", "AF_INET"), ("inet6", "AF_INET6"), ("unix", "AF_UNIX"), ("packet", "AF_PACKET")}
