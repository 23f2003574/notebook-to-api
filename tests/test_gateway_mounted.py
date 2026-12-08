"""The gateway routers are reachable only through the opt-in experimental set, and only with an admin key."""
import importlib
import sys

import pytest
from fastapi.testclient import TestClient

ADMIN = "a" * 24


def _dashboard(monkeypatch, tmp_path, experimental):
    for name, sub in (("UPLOAD_DIR", "up"), ("GENERATED_DIR", "gen"), ("GENERATED_APPS_DIR", "apps")):
        monkeypatch.setenv(f"NOTEBOOK_API_{name}", str(tmp_path / sub))
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_KEYS", f"admin:{ADMIN}:admin,reader:{'r' * 24}:read")
    monkeypatch.delenv("NOTEBOOK_API_DASHBOARD_KEY", raising=False)
    if experimental:
        monkeypatch.setenv("NOTEBOOK2API_EXPERIMENTAL_ROUTERS", "1")
    else:
        monkeypatch.delenv("NOTEBOOK2API_EXPERIMENTAL_ROUTERS", raising=False)
    sys.modules.pop("backend.dashboard", None)
    return importlib.import_module("backend.dashboard")


@pytest.fixture(autouse=True)
def _restore_dashboard():
    saved = sys.modules.get("backend.dashboard")
    yield
    if saved is not None:
        sys.modules["backend.dashboard"] = saved
    from backend.gateway import get_bootstrap  # the opt-in mount initialises the process-wide gateway; leave it as found

    if get_bootstrap().is_initialized:
        get_bootstrap().shutdown()


def test_gateway_is_absent_without_the_opt_in(monkeypatch, tmp_path):
    mod = _dashboard(monkeypatch, tmp_path, False)
    assert not any(p.startswith("/gateway") for p in mod.app.openapi()["paths"])
    assert TestClient(mod.app).get("/gateway/rate-limit/someone", headers={"X-API-Key": ADMIN}).status_code == 404


def test_gateway_routes_are_registered_in_openapi_when_opted_in(monkeypatch, tmp_path):
    paths = _dashboard(monkeypatch, tmp_path, True).app.openapi()["paths"]
    gateway = [p for p in paths if p.startswith("/gateway")]
    assert len(gateway) >= 20 and any(p.startswith("/gateway/rate-limit") for p in gateway) and any(p.startswith("/gateway/routes") for p in gateway)


def test_only_an_admin_key_reaches_the_gateway(monkeypatch, tmp_path):
    client = TestClient(_dashboard(monkeypatch, tmp_path, True).app)
    assert client.get("/gateway/rate-limit/someone", headers={"X-API-Key": "r" * 24}).status_code == 403
    assert client.post("/gateway/rate-limit", json={"name": "x"}, headers={"X-API-Key": "r" * 24}).status_code == 403
    assert client.get("/gateway/rate-limit/someone").status_code == 401
    assert client.get("/gateway/rate-limit/someone", headers={"X-API-Key": ADMIN}).status_code not in (401, 403)  # authorised; the client itself may be unknown


def test_the_validated_rate_limit_and_load_balancer_inputs_are_now_reachable(monkeypatch, tmp_path):
    client = TestClient(_dashboard(monkeypatch, tmp_path, True).app)
    headers = {"X-API-Key": ADMIN}
    bad = client.post("/gateway/rate-limit", content='{"client": "c", "limit": NaN, "window_seconds": 1}', headers={**headers, "content-type": "application/json"})
    assert bad.status_code == 422
