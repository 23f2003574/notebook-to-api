"""POST /gateway/rate-limit rejects malformed rules with 422 instead of a 500 or a rule that can never admit a request."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.gateway.rate_limiter import RateLimiter, get_rate_limiter, router

GOOD = {"client": "a", "strategy": "fixed_window", "limit": 5, "window_seconds": 1, "burst": 0}


@pytest.fixture
def api():
    limiter = RateLimiter()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_rate_limiter] = lambda: limiter
    return TestClient(app, raise_server_exceptions=False), limiter


def _post(http, **override):
    body = ",".join(f'"{k}":{v}' for k, v in {**{k: _json(v) for k, v in GOOD.items()}, **override}.items())
    return http.post("/gateway/rate-limit", content="{" + body + "}", headers={"content-type": "application/json"})


def _json(value):
    import json

    return json.dumps(value)


@pytest.mark.parametrize(
    "override",
    [
        {"limit": '"5"'}, {"limit": "null"}, {"limit": "true"}, {"limit": "2.5"}, {"limit": "[1]"},
        {"window_seconds": "NaN"}, {"window_seconds": "Infinity"}, {"window_seconds": "-Infinity"}, {"window_seconds": '"1"'},
        {"window_seconds": "true"}, {"window_seconds": "null"},
        {"burst": "null"}, {"burst": "1.5"}, {"burst": "true"}, {"burst": '"2"'},
        {"client": "[\"x\"]"}, {"client": "7"}, {"client": "null"},
        {"strategy": "[\"x\"]"}, {"strategy": "null"}, {"strategy": '"nope"'},
    ],
)
def test_malformed_rules_are_422_and_nothing_is_registered(api, override):
    client, limiter = api
    assert _post(client, **override).status_code == 422
    assert limiter._rules == {}


def test_a_valid_rule_still_registers_and_limits(api):
    client, limiter = api
    assert _post(client).status_code == 201
    assert _post(client).status_code == 409
    assert _post(client, client='"b"', window_seconds="0.5", strategy='"token_bucket"', burst="2").status_code == 201
    state = client.get("/gateway/rate-limit/a").json()
    assert state["allowed"] is True and state["limit"] == 5


def test_a_nan_window_can_no_longer_wedge_a_client_permanently():
    limiter = RateLimiter()
    with pytest.raises(ValueError):
        limiter.configure("a", "fixed_window", 1, float("nan"))
