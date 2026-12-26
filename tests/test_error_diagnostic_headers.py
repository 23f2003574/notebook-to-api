"""A failed call carries the exception type and notebook line in headers (never the message), correlated by X-Request-ID."""
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CELLS = ["def boom(x: int) -> int:\n    y = x\n    raise ValueError('db password=hunter2')\n"]


def _serve(tmp_path_factory, extra_env):
    requests = pytest.importorskip("requests")
    base = tmp_path_factory.mktemp("diag")
    nb = base / "nb.ipynb"
    nb.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": c} for c in CELLS]}))
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    subprocess.run([sys.executable, "-m", "backend.cli", "compile", str(nb), "--output", "app", "--no-resolve-versions"],
                   cwd=base, env=env, check=True, capture_output=True, timeout=180)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "app:app", "--port", str(port)], cwd=str(base / "app"),
                              env=dict(env, NOTEBOOK_API_KEY="k" * 20, **extra_env), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        try:
            socket.create_connection(("127.0.0.1", port), 0.5).close()
            break
        except OSError:
            time.sleep(0.5)
    return server, lambda body: requests.post(f"http://127.0.0.1:{port}/boom", json=body, headers={"X-API-Key": "k" * 20}, timeout=60)


@pytest.fixture(scope="module")
def visible(tmp_path_factory):
    server, call = _serve(tmp_path_factory, {})
    yield call
    server.terminate()
    server.wait(10)


@pytest.fixture(scope="module")
def hidden(tmp_path_factory):
    server, call = _serve(tmp_path_factory, {"NOTEBOOK_API_HIDE_ERROR_DETAILS": "true"})
    yield call
    server.terminate()
    server.wait(10)


def test_a_failing_call_reports_type_and_line_but_not_the_message_in_headers(visible):
    reply = visible({"x": 1})
    assert reply.status_code == 500
    assert reply.headers["X-Error-Type"] == "ValueError"
    assert reply.headers["X-Error-Location"].endswith("(notebook cell 1, line 3)")
    assert reply.headers["X-Request-ID"] and "hunter2" not in json.dumps(dict(reply.headers))


def test_a_validation_failure_has_no_notebook_location(visible):
    reply = visible({"x": "not a number"})
    assert reply.status_code == 422 and "X-Error-Location" not in reply.headers and reply.headers["X-Error-Category"] == "validation"


def test_hidden_error_details_also_withhold_the_notebook_line(hidden):
    reply = hidden({"x": 1})
    assert reply.status_code == 500 and "X-Error-Location" not in reply.headers and "hunter2" not in reply.text
