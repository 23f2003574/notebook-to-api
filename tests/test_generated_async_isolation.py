"""An `async def` notebook function runs in the same isolated child (and network block) as a sync one."""
import asyncio
import os
import socket
import time

import pytest
from fastapi.testclient import TestClient

from backend.generator.api_generator import generate_fastapi_code
from tests.test_generator import _register_fake_notebook_module

HEADERS = {"X-API-Key": "notebook-to-api-dev-key"}
pytestmark = pytest.mark.skipif(not hasattr(os, "fork"), reason="POSIX isolation")


def _net():
    try:
        socket.socket(socket.AF_INET, socket.SOCK_STREAM).close()
        return "OPEN"
    except OSError as exc:
        return "DENIED:" + type(exc).__name__


async def a_net():
    return _net()


def s_net():
    return _net()


async def a_pid():
    await asyncio.sleep(0)
    return os.getpid()


async def a_boom():
    raise ValueError("async failure")


async def a_gen():
    for i in range(3):
        yield i


async def a_sleep():
    await asyncio.sleep(30)
    return 1


async def a_marker(path):
    open(path, "w").write("ran")
    return 1


def _app(monkeypatch, **env):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_EXECUTION", env.pop("isolate", "1"))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    functions = [
        {"name": "a_net", "args": [], "return_type": "str", "is_async": True},
        {"name": "s_net", "args": [], "return_type": "str"},
        {"name": "a_pid", "args": [], "return_type": "int", "is_async": True},
        {"name": "a_boom", "args": [], "return_type": "int", "is_async": True},
        {"name": "a_gen", "args": [], "return_type": "list", "is_async": True},
        {"name": "a_sleep", "args": [], "return_type": "int", "is_async": True},
        {"name": "a_marker", "args": [{"name": "path", "type": "str"}], "return_type": "int", "is_async": True},
    ]
    code = generate_fastapi_code(functions)
    _register_fake_notebook_module(monkeypatch)
    ns = {"__name__": "generated_app"}
    exec(compile(code, "<generated>", "exec"), ns)
    for fn in (a_net, s_net, a_pid, a_boom, a_gen, a_sleep, a_marker):
        setattr(ns["notebook_module"], fn.__name__, fn)
    return ns, TestClient(ns["app"], raise_server_exceptions=False)


def _post(client, name, body=None):
    deadline = time.monotonic() + 10
    while True:
        r = client.post(f"/{name}", json=body or {}, headers=HEADERS)
        if r.status_code != 503 or time.monotonic() > deadline:
            return r
        time.sleep(0.05)


def test_async_and_sync_network_access_are_both_denied(monkeypatch):
    _, client = _app(monkeypatch)
    for name in ("a_net", "s_net"):
        assert _post(client, name).json()["result"].startswith("DENIED"), name


def test_without_isolation_an_async_function_still_has_the_network(monkeypatch):
    _, client = _app(monkeypatch, isolate="0")
    assert _post(client, "a_net").json()["result"] == "OPEN"


def test_async_computation_runs_in_a_child_process(monkeypatch):
    _, client = _app(monkeypatch)
    assert _post(client, "a_pid").json()["result"] != os.getpid()


def test_async_exceptions_and_generators_cross_the_boundary(monkeypatch):
    _, client = _app(monkeypatch)
    assert _post(client, "a_boom").status_code == 500
    assert _post(client, "a_gen").json()["result"] == [0, 1, 2]


def test_an_async_timeout_is_answered_504_and_the_child_is_gone(monkeypatch):
    from backend.runtime import isolated_execution as iso

    iso.terminate_active_processes(0.2)  # idle workers and children left by earlier tests of this process are not ours
    _, client = _app(monkeypatch, NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS="1")
    started = time.monotonic()
    r = _post(client, "a_sleep")
    assert r.status_code == 504 and time.monotonic() - started < 10
    assert iso.terminate_active_processes(0.2) == 0  # nothing is left running


def test_required_isolation_that_cannot_be_set_up_refuses_to_run_async_code(monkeypatch, tmp_path):
    ns, client = _app(monkeypatch, NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK="1")
    ns["_SECCOMP_ARCH"].clear()  # the generated runtime can no longer install the filter
    marker = tmp_path / "ran"
    r = _post(client, "a_marker", {"path": str(marker)})
    assert r.status_code >= 500 and not marker.exists()


def test_the_documented_default_no_longer_says_async_is_unisolated():
    from backend.generator.api_generator import GENERATED_APP_ENV_VARS

    text = next(e["description"] for e in GENERATED_APP_ENV_VARS if e["name"] == "NOTEBOOK_API_ISOLATE_EXECUTION")
    assert "Async functions run in the child too" in text and "not isolated" not in text
