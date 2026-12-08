"""The load-balancer endpoints reject malformed payloads with 422; a stringly "false" no longer leaves a backend routable."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.gateway.load_balancer import LoadBalancer, get_load_balancer, router

JSON = {"content-type": "application/json"}


@pytest.fixture
def api():
    balancer = LoadBalancer()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_load_balancer] = lambda: balancer
    return TestClient(app, raise_server_exceptions=False), balancer


@pytest.mark.parametrize(
    "body",
    [
        '{"name":"a","address":"h:1","weight":"3"}', '{"name":"a","address":"h:1","weight":null}',
        '{"name":"a","address":"h:1","weight":true}', '{"name":"a","address":"h:1","weight":2.5}',
        '{"name":["x"],"address":"h:1"}', '{"name":7,"address":"h:1"}', '{"name":"a","address":5}',
        '{"name":"a","address":null}',
    ],
)
def test_malformed_registrations_are_422_and_not_registered(api, body):
    http, balancer = api
    assert http.post("/gateway/backends", content=body, headers=JSON).status_code == 422
    assert balancer.list_backends() == []


@pytest.mark.parametrize("value", ['"false"', "0", "null", '"no"', "[]"])
def test_a_non_boolean_health_flag_is_422_and_the_backend_keeps_its_state(api, value):
    http, balancer = api
    http.post("/gateway/backends", content='{"name":"ok","address":"h:1"}', headers=JSON)
    response = http.post("/gateway/backends/ok/health", content='{"healthy":%s}' % value, headers=JSON)
    assert response.status_code == 422
    assert balancer.list_backends()[0].healthy is True


def test_valid_registration_and_health_changes_still_work(api):
    http, balancer = api
    assert http.post("/gateway/backends", content='{"name":"ok","address":"h:1","weight":3}', headers=JSON).status_code == 201
    assert http.post("/gateway/backends/ok/health", content='{"healthy":false}', headers=JSON).json()["healthy"] is False
    assert http.post("/gateway/backends/ok/health", content='{"healthy":true}', headers=JSON).json()["healthy"] is True
    assert http.post("/gateway/backends/missing/health", content='{"healthy":true}', headers=JSON).status_code == 404
