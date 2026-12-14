"""Wrongly typed fields in experimental-router request bodies are a 422, never a 500."""
import pytest
from fastapi.testclient import TestClient

import backend.dashboard as dashboard

ROUTES = [
    ("/plugins", "metadata"),
    ("/pipelines", "metadata"),
    ("/ai/models", "metadata"),
    ("/ai/models/m/versions", "metadata"),
    ("/gateway/routes", "metadata"),
    ("/cluster/workers", "metadata"),
    ("/cluster/schedule", "capability"),
    ("/cluster/scaling/evaluate", "capability"),
    ("/cluster/scaling/up", "capability"),
    ("/cluster/scaling/down", "capability"),
    ("/gateway/route", "payload"),
]
WRONG = {"metadata": ["x", 5, ["a"]], "payload": ["x", 5, ["a"]], "capability": [["cpu"], {"a": 1}, 5]}
BASE = {"job_id": "j", "name": "n", "version": "1.0.0", "path": "/p", "method": "GET", "worker_id": "w", "capabilities": ["cpu"]}


@pytest.fixture(scope="module")
def client():
    if not any(getattr(route, "path", "") == "/plugins" for route in dashboard.app.router.routes) and not any(
        "/plugins" in path for path in dashboard.app.openapi()["paths"]
    ):
        dashboard._mount_experimental_routers()
        dashboard.app.openapi_schema = None
    return TestClient(dashboard.app, raise_server_exceptions=False)


@pytest.mark.parametrize("path, field", ROUTES)
def test_a_wrongly_typed_field_is_a_422(client, path, field):
    for value in WRONG[field]:
        response = client.post(path, json={**BASE, field: value})
        assert response.status_code == 422, (path, value, response.status_code, response.text)
        assert response.json()["detail"]["field"] == field


@pytest.mark.parametrize("path", ["/cluster/schedule", "/cluster/scaling/up", "/cluster/workers"])
def test_a_missing_required_field_is_a_422(client, path):
    body = {key: value for key, value in BASE.items()}
    assert client.post(path, json=body).status_code == 422


def test_null_metadata_is_still_accepted_as_absent(client):
    response = client.post("/plugins", json={"name": "typed-null-meta", "version": "1.0.0", "metadata": None})
    assert response.status_code == 201, response.text


def test_valid_bodies_keep_working(client):
    assert client.post("/plugins", json={"name": "typed-ok", "version": "1.0.0", "metadata": {"tags": ["a"]}}).status_code == 201
    worker = {"worker_id": "typed-w", "capabilities": ["typed-cpu"], "metadata": {"hostname": "h", "region": "r", "version": "1"}}
    assert client.post("/cluster/workers", json=worker).status_code in (200, 201)
    assert client.post("/cluster/scaling/evaluate", json={"capability": "typed-cpu"}).status_code == 200
