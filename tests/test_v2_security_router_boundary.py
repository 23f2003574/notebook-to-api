"""The /v2 security routers are an explicit opt-in launch path and sit behind the dashboard's admin-scope boundary."""
import pytest
from fastapi.testclient import TestClient

import backend.app  # noqa: F401  (mounts the /v2 routers on the dashboard app)
from backend.dashboard import app, dashboard_app_path

ADMIN, READER, COMPILER = "a" * 24, "r" * 24, "c" * 24


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_KEYS", f"admin:{ADMIN}:admin,reader:{READER}:read,builder:{COMPILER}:compile")
    return TestClient(app, raise_server_exceptions=False)


def test_launcher_serves_v2_only_when_opted_in(monkeypatch):
    monkeypatch.delenv("NOTEBOOK2API_ENABLE_V2_SECURITY_ROUTERS", raising=False)
    assert dashboard_app_path() == "backend.dashboard:app"
    monkeypatch.setenv("NOTEBOOK2API_ENABLE_V2_SECURITY_ROUTERS", "0")
    assert dashboard_app_path() == "backend.dashboard:app"
    monkeypatch.setenv("NOTEBOOK2API_ENABLE_V2_SECURITY_ROUTERS", "1")
    assert dashboard_app_path() == "backend.app:app"


def test_v2_routes_are_in_openapi_without_duplicates():
    paths = app.openapi()["paths"]
    assert "/v2/security/dashboard" in paths
    ids = [op.get("operationId") for ops in paths.values() for op in ops.values() if isinstance(op, dict)]
    assert len(ids) == len(set(ids))


def test_unauthenticated_and_underscoped_keys_are_refused(client):
    assert client.get("/v2/security/dashboard").status_code == 401
    assert client.get("/v2/security/dashboard", headers={"X-API-Key": "w" * 24}).status_code == 401
    for key in (READER, COMPILER):
        denied = client.get("/v2/security/dashboard", headers={"X-API-Key": key})
        assert denied.status_code == 403 and "admin" in denied.json()["detail"]
        assert client.post("/v2/security/identities", headers={"X-API-Key": key},
                           json={"display_name": "x", "identity_type": "user"}).status_code == 403


def test_admin_key_reaches_v2_and_unknown_v2_paths_stay_404(client):
    headers = {"X-API-Key": ADMIN}
    assert client.get("/v2/security/dashboard", headers=headers).status_code == 200
    assert client.get("/v2/security/not-a-route", headers=headers).status_code == 404
    assert client.get("/v3/security/dashboard", headers=headers).status_code == 404
