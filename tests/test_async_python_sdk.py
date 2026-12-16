"""The generated async Python client works against a real server, and the synchronous client is unchanged."""
import asyncio
import http.server
import importlib.util
import inspect
import json
import logging
import socket
import sys
import threading
import time

import httpx
import pytest
import uvicorn

from backend.exporters.async_python_sdk import generate_python_async_sdk, to_async_source
from backend.exporters.sdk_generator import generate_python_sdk, generate_sdk_package
from backend.generator.api_generator import generate_fastapi_code
from tests.test_generator import _register_fake_notebook_module

KEY = "async-sdk-test-key-0123456789"


def add(a, b):
    return a + b


def slow(seconds):
    time.sleep(seconds)
    return 1


FUNCS = [
    {"name": "add", "args": [{"name": "a", "type": "int"}, {"name": "b", "type": "int"}], "return_type": "int"},
    {"name": "slow", "args": [{"name": "seconds", "type": "float"}], "return_type": "int"},
]


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    mp = pytest.MonkeyPatch()
    mp.setenv("NOTEBOOK_API_KEY", KEY)
    mp.setenv("NOTEBOOK_API_ISOLATE_EXECUTION", "0")
    _register_fake_notebook_module(mp)
    ns = {"__name__": "generated_app"}
    exec(compile(generate_fastapi_code(FUNCS), "<generated>", "exec"), ns)
    ns["notebook_module"].add, ns["notebook_module"].slow = add, slow
    out = tmp_path_factory.mktemp("sdk")
    (out / "openapi.json").write_text(json.dumps(ns["app"].openapi()))
    port = _free_port()
    # log_config=None: uvicorn must not reconfigure the process's logging (it sets uvicorn.error to non-propagating,
    # which silently breaks every later test that reads the log through caplog)
    saved = {name: (logging.getLogger(name).level, logging.getLogger(name).propagate, list(logging.getLogger(name).handlers))
             for name in ("uvicorn", "uvicorn.error", "uvicorn.access")}
    srv = uvicorn.Server(uvicorn.Config(ns["app"], host="127.0.0.1", port=port, log_level="error", log_config=None))
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}", out / "openapi.json", out
    srv.should_exit = True
    thread.join(5)
    for name, (level, propagate, handlers) in saved.items():
        logger = logging.getLogger(name)
        logger.setLevel(level)
        logger.propagate = propagate
        logger.handlers[:] = handlers
    mp.undo()


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _requests_stand_in():
    """The dev environment has no `requests`; the generated sync client only needs get/post/delete, HTTPError and
    responses with raise_for_status/json/text, which httpx provides with the same shape."""
    import types

    module = types.ModuleType("requests")
    if not hasattr(module, "HTTPError"):
        module.HTTPError = type("HTTPError", (Exception,), dict())
    module.HTTPError = httpx.HTTPError
    for verb in ("get", "post", "delete", "put", "patch"):
        setattr(module, verb, getattr(httpx, verb))
    return module


@pytest.fixture(scope="module")
def clients(server):
    _, openapi, out = server
    sync_path, async_path = out / "sync_client.py", out / "async_client.py"
    generate_python_sdk(str(openapi), str(sync_path))
    generate_python_async_sdk(str(openapi), str(async_path))
    mp = pytest.MonkeyPatch()
    if importlib.util.find_spec("requests") is None:
        mp.setitem(sys.modules, "requests", _requests_stand_in())
    try:
        return _load(sync_path, "n2a_sync_sdk"), _load(async_path, "n2a_async_sdk")
    finally:
        mp.undo()


def run(coro):
    return asyncio.run(coro)


def test_an_async_call_returns_the_endpoints_result_with_authentication(server, clients):
    url = server[0]
    _, mod = clients

    async def go():
        async with mod.AsyncNotebookAPIClient(url, api_key=KEY) as client:
            return await client.add({"a": 2, "b": 3}), await client.health()

    result, health = run(go())
    assert result == {"result": 5} and health["status"] == "healthy"


def test_a_wrong_key_raises_with_the_servers_detail(server, clients):
    async def go():
        async with clients[1].AsyncNotebookAPIClient(server[0], api_key="wrong", max_retries=0) as client:
            await client.add({"a": 1, "b": 1})

    with pytest.raises(httpx.HTTPStatusError) as caught:
        run(go())
    assert caught.value.response.status_code in (401, 403)


def test_a_slow_call_hits_the_clients_timeout(server, clients):
    async def go():
        async with clients[1].AsyncNotebookAPIClient(server[0], api_key=KEY, timeout=0.3, max_retries=0) as client:
            await client.slow({"seconds": 3})

    with pytest.raises(httpx.TimeoutException):
        run(go())


def test_concurrent_calls_do_not_block_the_event_loop(server, clients):
    async def go():
        async with clients[1].AsyncNotebookAPIClient(server[0], api_key=KEY) as client:
            started = time.monotonic()
            results = await asyncio.gather(*[client.slow({"seconds": 0.5}) for _ in range(4)])
            return results, time.monotonic() - started

    results, elapsed = run(go())
    assert [r["result"] for r in results] == [1, 1, 1, 1] and elapsed < 1.9  # overlapped, not 4 x 0.5 s in a row


class _Flaky(http.server.BaseHTTPRequestHandler):
    hits = 0
    fail_first = 2

    def do_GET(self):
        type(self).hits += 1
        if type(self).hits <= type(self).fail_first:
            self.send_response(503)
            self.send_header("Retry-After", "0")
            self.end_headers()
            return
        body = b'{"status": "healthy"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def flaky():
    _Flaky.hits = 0
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Flaky)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_transient_failures_are_retried_and_then_succeed(flaky, clients):
    async def go():
        async with clients[1].AsyncNotebookAPIClient(flaky, api_key=KEY, max_retries=3, backoff_factor=0) as client:
            return await client.health()

    assert run(go()) == {"status": "healthy"} and _Flaky.hits == 3


def test_retries_are_bounded_and_the_last_error_is_raised(flaky, clients):
    _Flaky.fail_first = 99

    async def go():
        async with clients[1].AsyncNotebookAPIClient(flaky, api_key=KEY, max_retries=2, backoff_factor=0) as client:
            await client.health()

    try:
        with pytest.raises(httpx.HTTPStatusError) as caught:
            run(go())
        assert caught.value.response.status_code == 503 and _Flaky.hits == 3  # first attempt + 2 retries
    finally:
        _Flaky.fail_first = 2


def test_the_context_manager_closes_the_connection_pool(server, clients):
    async def go():
        client = clients[1].AsyncNotebookAPIClient(server[0], api_key=KEY)
        async with client:
            await client.health()
            assert client._http._client is not None
        return client

    client = run(go())
    assert client._http._client is None
    run(client.aclose())  # closing twice is safe


def test_every_public_synchronous_method_has_an_async_twin_with_the_same_signature(clients):
    sync_mod, async_mod = clients
    sync_methods = {n: f for n, f in inspect.getmembers(sync_mod.NotebookAPIClient, inspect.isfunction) if not n.startswith("_")}
    async_methods = {n: f for n, f in inspect.getmembers(async_mod.AsyncNotebookAPIClient, inspect.isfunction) if not n.startswith("_")}
    for name, fn in sync_methods.items():
        assert inspect.iscoroutinefunction(async_methods[name]), name
        assert list(inspect.signature(fn).parameters) == list(inspect.signature(async_methods[name]).parameters), name
    assert {"aclose"} == set(async_methods) - set(sync_methods)


def test_the_synchronous_client_still_works_unchanged(server, clients):
    sync_mod, _ = clients
    client = sync_mod.NotebookAPIClient(server[0], api_key=KEY)
    assert client.add({"a": 4, "b": 5}) == {"result": 9}
    assert "httpx" not in inspect.getsource(sync_mod) and "async def" not in inspect.getsource(sync_mod)


def test_the_async_module_has_no_executable_reference_to_requests(clients):
    source = inspect.getsource(clients[1])
    assert "import requests" not in source and "requests.get(" not in source and "requests.post(" not in source
    assert "time.sleep(" not in source and "TypedDict" in source  # same schemas as the sync client


def test_only_a_generated_sync_client_can_be_transformed():
    with pytest.raises(ValueError):
        to_async_source("print('not a client')")


def test_the_package_ships_both_clients_and_declares_the_async_dependency(server, tmp_path):
    written = generate_sdk_package(str(server[1]), str(tmp_path / "pkg"), language="python", package_name="demo_sdk")
    assert "demo_sdk/client.py" in written and "demo_sdk/async_client.py" in written
    pyproject = (tmp_path / "pkg" / "pyproject.toml").read_text()
    assert 'dependencies = ["requests>=2.28"]' in pyproject and 'async = ["httpx>=0.24"]' in pyproject
    assert "AsyncNotebookAPIClient" in (tmp_path / "pkg" / "README.md").read_text()
    assert "httpx" in (tmp_path / "pkg" / "demo_sdk" / "async_client.py").read_text()


def test_the_cli_writes_the_async_client(server, tmp_path):
    import subprocess

    out = tmp_path / "c.py"
    done = subprocess.run([sys.executable, "-m", "backend.cli", "export-sdk", "--openapi", str(server[1]), "--language", "python-async",
                           "--output", str(out)], capture_output=True, text=True, cwd=str(__import__("pathlib").Path(__file__).resolve().parent.parent))
    assert done.returncode == 0, done.stderr
    assert "class AsyncNotebookAPIClient" in out.read_text()


def test_async_export_does_not_print_the_scratch_path_of_the_intermediate_sync_client(tmp_path, capsys):
    import json
    from backend.exporters.async_python_sdk import generate_python_async_sdk

    spec = tmp_path / "openapi.json"
    spec.write_text(json.dumps({"openapi": "3.0.0", "info": {"title": "T", "version": "1"}, "paths": {}}))
    out = tmp_path / "sdk" / "async_client.py"
    generate_python_async_sdk(str(spec), str(out))
    printed = capsys.readouterr().out
    assert printed.strip() == f"Python async SDK generated at {out}"
