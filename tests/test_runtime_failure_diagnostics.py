import importlib
import json
import sys

import nbformat
import pytest
from fastapi.testclient import TestClient

from backend.compiler import compile_notebook

SOURCE = '''import time
import numpy as np

def boom(x: int) -> int:
    raise ValueError("secret-token-123 leaked in message")

def slow(x: int) -> int:
    time.sleep(5)
    return x

def hog(n: int) -> int:
    return len(bytearray(n * 1024 * 1024 * 1024))

def bad() -> object:
    return object()

def fine(x: int) -> int:
    return x
'''
H = {"X-API-Key": "diag-key"}


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("diag")
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell(SOURCE)]
    nbformat.write(nb, str(tmp / "nb.ipynb"))
    compile_notebook(str(tmp / "nb.ipynb"), str(tmp / "diagapp"))
    mp = pytest.MonkeyPatch()
    mp.setenv("NOTEBOOK_API_KEY", "diag-key")
    mp.setenv("NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS", "1")
    mp.setenv("NOTEBOOK_API_JSON_LOGS", "1")
    mp.syspath_prepend(str(tmp))
    for name in [m for m in sys.modules if m.startswith("diagapp")]:
        del sys.modules[name]
    module = importlib.import_module("diagapp.app")
    yield TestClient(module.app, raise_server_exceptions=False)
    mp.undo()


def _entry(capsys):
    lines = [json.loads(l) for l in capsys.readouterr().out.splitlines() if l.startswith("{") and "error_category" in l]
    return lines[-1] if lines else None


def test_each_failure_kind_gets_its_category_header(client):
    assert client.post("/fine", json={"x": 1}, headers=H).headers.get("X-Error-Category") is None
    assert client.post("/fine", json={"x": "a"}, headers=H).headers["X-Error-Category"] == "validation"
    assert client.post("/fine", json={"x": 1}).headers["X-Error-Category"] == "authentication"
    assert client.post("/boom", json={"x": 1}, headers=H).headers["X-Error-Category"] == "execution"
    assert client.post("/slow", json={"x": 1}, headers=H).headers["X-Error-Category"] == "timeout"
    assert client.post("/nonexistent", json={}, headers=H).headers["X-Error-Category"] == "not_found"


def test_serialization_failure_is_distinguished(client):
    r = client.post("/bad", json={}, headers=H)
    assert r.status_code == 500 and r.headers["X-Error-Category"] == "serialization"


def test_log_entry_carries_function_type_and_correlation_id_but_no_message_or_body(client, capsys):
    r = client.post("/boom", json={"x": 12345}, headers={**H, "X-Request-ID": "corr-1"})
    out = capsys.readouterr().out
    entry = [json.loads(l) for l in out.splitlines() if l.startswith("{") and '"error_category"' in l][-1]
    assert entry["request_id"] == "corr-1" and r.headers["X-Request-ID"] == "corr-1"
    assert entry["error_category"] == "execution" and entry["error_function"] == "boom"
    assert entry["error_type"] in ("ValueError", "IsolatedExecutionError")
    assert "secret-token-123" not in out.split('"error_category"')[1].split("\n")[0]
    assert "12345" not in json.dumps(entry)


def test_successful_requests_log_no_error_fields(client, capsys):
    client.post("/fine", json={"x": 1}, headers=H)
    out = [l for l in capsys.readouterr().out.splitlines() if l.startswith("{")]
    assert out and all("error_category" not in l for l in out)
