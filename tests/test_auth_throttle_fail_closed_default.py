"""Production authentication never silently counts failures per worker; health and metrics report the store."""
import pytest
from fastapi.testclient import TestClient

from backend import auth_metrics, dashboard, dashboard_rate_limit as rl


@pytest.fixture
def production(monkeypatch, tmp_path):
    monkeypatch.delenv("NOTEBOOK_API_DASHBOARD_LOCAL_DEV", raising=False)
    monkeypatch.delenv("NOTEBOOK_API_DASHBOARD_AUTH_THROTTLE_FAIL_CLOSED", raising=False)
    monkeypatch.delenv("NOTEBOOK_API_DASHBOARD_RATE_LIMIT_DB", raising=False)
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_KEY", "k" * 24)
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_RATE_LIMIT_PER_MINUTE", "0")
    rl.STATS.pop("auth_store_degraded", None)
    return tmp_path


def test_fail_closed_is_the_default_and_local_development_is_the_only_implicit_opt_out(monkeypatch):
    monkeypatch.delenv("NOTEBOOK_API_DASHBOARD_AUTH_THROTTLE_FAIL_CLOSED", raising=False)
    monkeypatch.delenv("NOTEBOOK_API_DASHBOARD_LOCAL_DEV", raising=False)
    assert rl.auth_throttle_fail_closed() is True
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_LOCAL_DEV", "1")
    assert rl.auth_throttle_fail_closed() is False
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_AUTH_THROTTLE_FAIL_CLOSED", "1")
    assert rl.auth_throttle_fail_closed() is True


def test_an_unconfigured_store_refuses_authentication_in_production(production):
    client = TestClient(dashboard.app)
    bad = client.get("/api/notebooks", headers={"X-API-Key": "wrong"})
    good = client.get("/api/notebooks", headers={"X-API-Key": "k" * 24})
    assert bad.status_code == 503 and good.status_code == 503
    assert rl.STATS["auth_store_degraded"] >= 2


def test_local_development_keeps_per_process_counting(production, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_LOCAL_DEV", "1")
    client = TestClient(dashboard.app)
    assert client.get("/api/notebooks", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.get("/api/notebooks", headers={"X-API-Key": "k" * 24}).status_code != 503


def test_a_configured_store_authenticates_and_an_outage_refuses(production, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_RATE_LIMIT_DB", str(production / "rl.db"))
    client = TestClient(dashboard.app)
    assert client.get("/api/notebooks", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.get("/api/notebooks", headers={"X-API-Key": "k" * 24}).status_code != 503
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_RATE_LIMIT_DB", str(production / "missing-dir" / "x" / "rl.db"))
    monkeypatch.setattr(rl, "_connect", lambda path: (_ for _ in ()).throw(OSError("down")))
    assert client.get("/api/notebooks", headers={"X-API-Key": "wrong"}).status_code == 503


def test_health_and_metrics_report_the_real_store_state_without_secrets(production, monkeypatch):
    assert rl.auth_store_status()["state"] == "not_configured"
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_RATE_LIMIT_DB", str(production / "rl.db"))
    status = rl.auth_store_status()
    assert status["state"] == "shared" and status["fail_closed"] is True
    text = auth_metrics.prometheus_text()
    assert "notebook_to_api_dashboard_auth_store_ready 1" in text
    assert str(production) not in text and "k" * 24 not in text
    monkeypatch.setattr(rl, "_connect", lambda path: (_ for _ in ()).throw(OSError("down")))
    assert rl.auth_store_status()["state"] == "unavailable"
    assert "notebook_to_api_dashboard_auth_store_ready 0" in auth_metrics.prometheus_text()


def test_the_health_endpoint_includes_the_store_state(production, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_LOCAL_DEV", "1")
    body = TestClient(dashboard.app).get("/api/health", headers={"X-API-Key": "k" * 24}).json()
    assert body["auth_throttle"]["state"] == "not_configured" and body["auth_throttle"]["fail_closed"] is False
