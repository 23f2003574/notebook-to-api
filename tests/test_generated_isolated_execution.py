import multiprocessing as mp
import os
import time

import pytest
from fastapi.testclient import TestClient

from backend.generator.api_generator import generate_fastapi_code
from tests.test_generator import _register_fake_notebook_module

HEADERS = {"X-API-Key": "notebook-to-api-dev-key"}


def _client(monkeypatch, timeout="1"):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_EXECUTION", "1")
    monkeypatch.setenv("NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS", timeout)
    functions = [
        {"name": "add", "args": [{"name": "a", "type": "int"}, {"name": "b", "type": "int"}], "return_type": "int"},
        {"name": "hang", "args": [], "return_type": "dict"},
        {"name": "nap", "args": [], "return_type": "int"},
        {"name": "bloat", "args": [], "return_type": "int"},
        {"name": "spin", "args": [], "return_type": "int"},
        {"name": "crash", "args": [], "return_type": "dict"},
    ]
    code = generate_fastapi_code(functions)
    _register_fake_notebook_module(monkeypatch)
    ns = {"__name__": "generated_app"}
    exec(compile(code, "<generated>", "exec"), ns)
    nb = ns["notebook_module"]
    nb.add = lambda a, b: a + b
    nb.hang = lambda: time.sleep(60)
    nb.bloat = lambda: len(bytearray(8 * 1024**3))
    nb.spin = lambda: [None for _ in iter(int, 1)]
    nb.crash = lambda: os._exit(7)
    return TestClient(ns["app"])


def _no_children():
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if not mp.active_children():
            return True
        time.sleep(0.05)
    return False


def test_isolated_success_keeps_contract(monkeypatch):
    r = _client(monkeypatch).post("/add", json={"a": 2, "b": 3}, headers=HEADERS)
    assert r.status_code == 200
    assert r.json() == {"result": 5}


def test_timeout_is_504_child_reaped_and_next_request_works(monkeypatch):
    client = _client(monkeypatch)
    start = time.monotonic()
    r = client.post("/hang", json={}, headers=HEADERS)
    assert r.status_code == 504
    assert time.monotonic() - start < 30
    assert _no_children()
    assert client.post("/add", json={"a": 1, "b": 1}, headers=HEADERS).json() == {"result": 2}


def test_child_crash_is_controlled_500_without_traceback(monkeypatch):
    r = _client(monkeypatch).post("/crash", json={}, headers=HEADERS)
    assert r.status_code == 500
    assert "Traceback" not in r.text
    assert _no_children()


def test_auth_and_validation_unchanged(monkeypatch):
    client = _client(monkeypatch)
    assert client.post("/add", json={"a": 1, "b": 2}).status_code == 401
    assert client.post("/add", json={"a": "x", "b": 2}, headers=HEADERS).status_code == 422


def test_memory_limit_returns_controlled_500_and_next_request_works(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_MEMORY_LIMIT_MB", "4096")
    client = _client(monkeypatch, timeout="30")  # the limit, not a loaded host's clock, must end the call
    r = client.post("/bloat", json={}, headers=HEADERS)
    assert r.status_code == 500
    assert "memory limit exceeded" in r.text
    assert "Traceback" not in r.text
    assert _no_children()
    assert client.post("/add", json={"a": 1, "b": 1}, headers=HEADERS).json() == {"result": 2}


def test_cpu_limit_returns_controlled_500_and_next_request_works(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_CPU_LIMIT_SECONDS", "1")
    client = _client(monkeypatch, timeout="30")
    r = client.post("/spin", json={}, headers=HEADERS)
    assert r.status_code == 500
    assert "CPU limit exceeded" in r.text
    assert _no_children()
    assert client.post("/add", json={"a": 1, "b": 1}, headers=HEADERS).json() == {"result": 2}


@pytest.mark.parametrize("var,value,match", [
    ("NOTEBOOK_API_ISOLATE_MEMORY_LIMIT_MB", "512", "NOTEBOOK_API_ISOLATE_EXECUTION=1"),
    ("NOTEBOOK_API_ISOLATE_CPU_LIMIT_SECONDS", "5", "NOTEBOOK_API_ISOLATE_EXECUTION=1"),
    ("NOTEBOOK_API_ISOLATE_MEMORY_LIMIT_MB", "1", "at least 16"),
    ("NOTEBOOK_API_ISOLATE_CPU_LIMIT_SECONDS", "-1", "must not be negative"),
    ("NOTEBOOK_API_ISOLATE_CPU_LIMIT_SECONDS", "abc", "must be a number"),
])
def test_invalid_limit_configuration_refuses_to_start(monkeypatch, var, value, match):
    monkeypatch.setenv(var, value)
    _register_fake_notebook_module(monkeypatch)
    code = generate_fastapi_code([{"name": "add", "args": [], "return_type": "int"}])
    with pytest.raises(RuntimeError, match=match):
        exec(compile(code, "<generated>", "exec"), {"__name__": "generated_app"})


def _slow_client(monkeypatch, timeout="0"):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_MAX_PROCESSES", "1")
    client = _client(monkeypatch, timeout=timeout)
    client.app  # noqa: B018
    return client


def _wait_for_capacity(client):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        r = client.post("/add", json={"a": 1, "b": 1}, headers=HEADERS)
        if r.status_code == 200:
            return r
        assert r.status_code == 503
        time.sleep(0.1)
    raise AssertionError("slot never recovered")


def test_excess_concurrent_request_gets_503_then_capacity_recovers(monkeypatch):
    import threading

    client = _slow_client(monkeypatch)
    import sys
    nb = sys.modules["generated.runtime.notebook_module"]
    nb.nap = lambda: time.sleep(1.5) or 1
    results = {}

    def first():
        results["first"] = client.post("/nap", json={}, headers=HEADERS)

    t = threading.Thread(target=first)
    t.start()
    time.sleep(0.7)
    rejected = client.post("/add", json={"a": 1, "b": 1}, headers=HEADERS)
    t.join()
    assert rejected.status_code == 503
    assert rejected.headers["retry-after"] == "1"
    assert results["first"].status_code == 200
    assert _wait_for_capacity(client).json() == {"result": 2}


def test_timed_out_and_crashed_children_release_their_slot(monkeypatch):
    client = _slow_client(monkeypatch, timeout="1")
    assert client.post("/hang", json={}, headers=HEADERS).status_code == 504
    assert _wait_for_capacity(client).status_code == 200
    assert client.post("/crash", json={}, headers=HEADERS).status_code == 500
    assert _wait_for_capacity(client).status_code == 200
    assert _no_children()


def test_unlimited_by_default_never_returns_503(monkeypatch):
    client = _client(monkeypatch)
    assert all(client.post("/add", json={"a": 1, "b": 1}, headers=HEADERS).status_code == 200 for _ in range(3))
