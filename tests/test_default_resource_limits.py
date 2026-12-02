"""A generated app limits memory, CPU, files and concurrent calls of isolated notebook code by default."""
import json
import os
import resource
import time

import pytest
from fastapi.testclient import TestClient

from backend import compiler
from backend.generator.api_generator import generate_fastapi_code
from tests.test_generator import _register_fake_notebook_module

HEADERS = {"X-API-Key": "notebook-to-api-dev-key"}
pytestmark = pytest.mark.skipif(not hasattr(os, "fork"), reason="POSIX isolation")


def hog(mb):
    return len(bytearray(int(mb) * 1024 * 1024))


def burn():
    while True:
        pass


def write_big(path, mb):
    with open(path, "wb") as f:
        f.write(b"x" * int(mb) * 1024 * 1024)
    return 1


def open_many(path, n):
    handles = [open(path) for _ in range(int(n))]
    return len(handles)


def raise_own_limits():
    out = []
    for name in ("RLIMIT_AS", "RLIMIT_CPU", "RLIMIT_FSIZE", "RLIMIT_NOFILE"):
        which = getattr(resource, name)
        soft, hard = resource.getrlimit(which)
        try:
            resource.setrlimit(which, (resource.RLIM_INFINITY, resource.RLIM_INFINITY))
            out.append(name + "=RAISED")
        except (ValueError, OSError):
            out.append(name + "=held")
    return " ".join(out)


def quick():
    return 7


FUNCS = (hog, burn, write_big, open_many, raise_own_limits, quick)


def _app(monkeypatch, isolate="1", **env):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_EXECUTION", isolate)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    functions = [
        {"name": "hog", "args": [{"name": "mb", "type": "int"}], "return_type": "int"},
        {"name": "burn", "args": [], "return_type": "int"},
        {"name": "write_big", "args": [{"name": "path", "type": "str"}, {"name": "mb", "type": "int"}], "return_type": "int"},
        {"name": "open_many", "args": [{"name": "path", "type": "str"}, {"name": "n", "type": "int"}], "return_type": "int"},
        {"name": "raise_own_limits", "args": [], "return_type": "str"},
        {"name": "quick", "args": [], "return_type": "int"},
    ]
    ns = {"__name__": "generated_app"}
    _register_fake_notebook_module(monkeypatch)
    exec(compile(generate_fastapi_code(functions), "<generated>", "exec"), ns)
    for fn in FUNCS:
        setattr(ns["notebook_module"], fn.__name__, fn)
    return ns, TestClient(ns["app"], raise_server_exceptions=False)


def _post(client, name, body=None):
    deadline = time.monotonic() + 10
    while True:
        r = client.post(f"/{name}", json=body or {}, headers=HEADERS)
        if r.status_code != 503 or time.monotonic() > deadline:
            return r
        time.sleep(0.05)


def test_the_defaults_are_applied_without_any_configuration(monkeypatch):
    ns, _ = _app(monkeypatch)
    assert (ns["ISOLATE_MEMORY_HEADROOM_MB"], ns["ISOLATE_CPU_LIMIT_SECONDS"], ns["ISOLATE_MAX_PROCESSES"],
            ns["ISOLATE_MAX_OPEN_FILES"], ns["ISOLATE_MAX_FILE_MB"]) == (1024, 120, 8, 256, 512)
    assert ns["ISOLATE_MEMORY_LIMIT_MB"] == 0  # no absolute cap unless asked for


def test_a_normal_call_still_works_under_the_defaults(monkeypatch):
    _, client = _app(monkeypatch)
    assert _post(client, "quick").json() == {"result": 7}


def test_a_memory_exhausting_call_fails_safely_by_default(monkeypatch):
    _, client = _app(monkeypatch)
    r = _post(client, "hog", {"mb": 3000})
    assert r.status_code >= 400 and "3145728000" not in r.text
    assert _post(client, "quick").json() == {"result": 7}  # the service keeps serving


def test_the_memory_cap_follows_the_size_the_application_already_has(monkeypatch):
    """A large application (big libraries loaded before the fork) must not have every call refused: the cap is the
    inherited address space plus the headroom, not an absolute number."""
    _, client = _app(monkeypatch)
    ballast = bytearray(1500 * 1024 * 1024)  # the parent now occupies far more than 1 GB, as an app with torch would
    try:
        assert _post(client, "quick").json() == {"result": 7}
        assert _post(client, "hog", {"mb": 100}).json() == {"result": 100 * 1024 * 1024}
        assert _post(client, "hog", {"mb": 3000}).status_code >= 400
    finally:
        del ballast


def test_memory_within_the_limit_is_allowed(monkeypatch):
    _, client = _app(monkeypatch)
    assert _post(client, "hog", {"mb": 50}).json() == {"result": 50 * 1024 * 1024}


def test_cpu_time_is_bounded(monkeypatch):
    _, client = _app(monkeypatch, NOTEBOOK_API_ISOLATE_CPU_LIMIT_SECONDS="1")
    started = time.monotonic()
    assert _post(client, "burn").status_code >= 400
    assert time.monotonic() - started < 15


def test_oversized_file_writes_are_rejected(monkeypatch, tmp_path):
    _, client = _app(monkeypatch, NOTEBOOK_API_ISOLATE_MAX_FILE_MB="1")
    assert _post(client, "write_big", {"path": str(tmp_path / "big"), "mb": 5}).status_code >= 400
    assert _post(client, "write_big", {"path": str(tmp_path / "ok"), "mb": 0}).status_code == 200


def test_file_descriptor_exhaustion_is_contained(monkeypatch, tmp_path):
    _, client = _app(monkeypatch, NOTEBOOK_API_ISOLATE_MAX_OPEN_FILES="32")
    target = tmp_path / "f"
    target.write_text("x")
    assert _post(client, "open_many", {"path": str(target), "n": 500}).status_code >= 400
    assert _post(client, "open_many", {"path": str(target), "n": 3}).json() == {"result": 3}


def test_a_notebook_cannot_raise_the_limits_it_was_started_with(monkeypatch):
    _, client = _app(monkeypatch, NOTEBOOK_API_ISOLATE_MEMORY_LIMIT_MB="512", NOTEBOOK_API_ISOLATE_CPU_LIMIT_SECONDS="30",
                     NOTEBOOK_API_ISOLATE_MAX_FILE_MB="10", NOTEBOOK_API_ISOLATE_MAX_OPEN_FILES="64")
    result = _post(client, "raise_own_limits").json()["result"]
    assert "RAISED" not in result and result.count("held") == 4


def test_a_deployment_can_override_and_zero_is_the_visible_opt_out(monkeypatch):
    ns, _ = _app(monkeypatch, NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB="0", NOTEBOOK_API_ISOLATE_MAX_PROCESSES="3")
    assert ns["ISOLATE_MEMORY_HEADROOM_MB"] == 0 and ns["ISOLATE_MAX_PROCESSES"] == 3
    _, client = _app(monkeypatch, NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB="0")
    assert _post(client, "hog", {"mb": 1200}).json() == {"result": 1200 * 1024 * 1024}


def test_the_limits_are_recorded_in_compile_metadata_and_carried_by_the_deployment_files(tmp_path):
    import nbformat

    nb = nbformat.v4.new_notebook()
    nb.cells.append(nbformat.v4.new_code_cell("def f(a: int) -> int:\n    return a\n"))
    path = tmp_path / "n.ipynb"
    nbformat.write(nb, path)
    out = tmp_path / "out"
    compiler.compile_notebook(str(path), str(out))
    limits = json.loads((out / compiler.COMPILE_METADATA_FILENAME).read_text())["security_profile"]["resource_limits"]
    assert limits["memory_headroom_mb"] == 1024 and limits["cpu_seconds"] == 120 and limits["max_file_mb"] == 512
    assert "NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB=${NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB:-1024}" in (out / "docker-compose.yml").read_text()
    assert 'name: NOTEBOOK_API_ISOLATE_CPU_LIMIT_SECONDS\n              value: "120"' in (out / "kubernetes.yaml").read_text()


def test_the_default_limits_in_the_deployment_files_do_not_stop_an_app_that_switches_isolation_off(monkeypatch):
    """docker-compose and Kubernetes carry the limit defaults; a deployment that sets ISOLATE_EXECUTION=0 (the documented
    opt-out) must still start, with those inert values ignored."""
    ns, client = _app(monkeypatch, isolate="0", NOTEBOOK_API_ISOLATE_MAX_FILE_MB="512", NOTEBOOK_API_ISOLATE_MAX_OPEN_FILES="256",
                      NOTEBOOK_API_ISOLATE_MAX_PROCESSES="8", NOTEBOOK_API_ISOLATE_CPU_LIMIT_SECONDS="120",
                      NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB="1024")
    assert ns["ISOLATE_EXECUTION"] is False and ns["ISOLATE_MAX_FILE_MB"] == 0 and ns["ISOLATE_MAX_PROCESSES"] == 0
    assert _post(client, "quick").json() == {"result": 7}


def test_a_non_default_limit_without_isolation_is_still_refused(monkeypatch):
    with pytest.raises(RuntimeError, match="has no effect unless NOTEBOOK_API_ISOLATE_EXECUTION=1"):
        _app(monkeypatch, isolate="0", NOTEBOOK_API_ISOLATE_MAX_FILE_MB="7")
