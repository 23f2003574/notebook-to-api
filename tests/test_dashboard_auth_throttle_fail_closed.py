"""A broken shared failed-authentication store must not silently weaken brute-force protection."""
import logging
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from backend import dashboard, dashboard_rate_limit as rl
from backend.generator import dashboard_deployment

KEY = "correct-horse-battery-staple"


@pytest.fixture
def shared(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_RATE_LIMIT_DB", str(tmp_path / "shared.db"))
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_AUTH_FAILURE_LIMIT_PER_MINUTE", "3")
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_KEY", KEY)
    return tmp_path / "shared.db"


def _break_store(monkeypatch):
    def boom(*a, **k):
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(rl, "hit", boom)
    monkeypatch.setattr(rl, "peek_window", boom)


def test_retry_after_is_the_real_time_remaining(shared):
    now = time.time()
    for _ in range(3):
        rl.hit(str(shared), "203.0.113.9", now - 40, 60, "auth_failures")
    retry = dashboard._auth_retry_after_if_blocked("203.0.113.9")
    assert 10 <= retry <= 21  # 60s window, 40s used; the lower bound leaves room for a slow runner


def test_fail_closed_refuses_instead_of_counting_per_worker(shared, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_AUTH_THROTTLE_FAIL_CLOSED", "1")
    _break_store(monkeypatch)
    with pytest.raises(dashboard.AuthThrottleUnavailable):
        dashboard._auth_retry_after_if_blocked("203.0.113.9")
    with pytest.raises(dashboard.AuthThrottleUnavailable):
        dashboard._auth_record_failure("203.0.113.9")
    assert dashboard._AUTH_FAILURES == {} or "203.0.113.9" not in dashboard._AUTH_FAILURES


def test_the_middleware_answers_503_not_a_free_guess(shared, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_AUTH_THROTTLE_FAIL_CLOSED", "1")
    _break_store(monkeypatch)
    client = TestClient(dashboard.app, client=("203.0.113.9", 5000))
    response = client.get("/api/notebooks", headers={"X-API-Key": "wrong"})
    assert response.status_code == 503 and response.headers["Retry-After"]
    assert client.get("/api/notebooks", headers={"X-API-Key": KEY}).status_code == 503  # checked before the key is compared


def test_compatibility_mode_degrades_visibly(shared, monkeypatch, caplog):
    monkeypatch.delenv("NOTEBOOK_API_DASHBOARD_AUTH_THROTTLE_FAIL_CLOSED", raising=False)
    _break_store(monkeypatch)
    before = rl.STATS.get("auth_store_degraded", 0)
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        assert dashboard._auth_record_failure("198.51.100.4") == 1  # counted in this worker only
    assert rl.STATS["auth_store_degraded"] == before + 1
    assert "this worker only" in caplog.text


def test_only_a_digest_of_the_client_is_stored(shared):
    rl.hit(str(shared), "203.0.113.9", time.time(), 60, "auth_failures")
    rows = sqlite3.connect(shared).execute("SELECT client FROM auth_failures").fetchall()
    assert rows and all("203.0.113.9" not in r[0] and len(r[0]) == 32 for r in rows)


def test_generated_deployments_enable_fail_closed():
    source = open(dashboard_deployment.__file__).read()
    assert source.count("NOTEBOOK_API_DASHBOARD_AUTH_THROTTLE_FAIL_CLOSED") == 3  # Dockerfile, Compose, Kubernetes
