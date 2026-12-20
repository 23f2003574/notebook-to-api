"""X-Request-Timeout-Seconds lets a caller shorten (never lengthen) how long a call may run."""
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CELLS = ["import time\ndef nap(n: int = 5) -> str:\n    time.sleep(n)\n    return 'done'\n"]


@pytest.fixture(scope="module")
def service(tmp_path_factory):
    requests = pytest.importorskip("requests")
    base = tmp_path_factory.mktemp("timeout")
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
                              env=dict(env, NOTEBOOK_API_KEY="k" * 20, NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS="30"),
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        try:
            socket.create_connection(("127.0.0.1", port), 0.5).close()
            break
        except OSError:
            time.sleep(0.5)

    def call(seconds=None, body=None):
        headers = {"X-API-Key": "k" * 20}
        if seconds is not None:
            headers["X-Request-Timeout-Seconds"] = seconds
        return requests.post(f"http://127.0.0.1:{port}/nap", json=body or {"n": 20}, headers=headers, timeout=60)
    yield call
    server.terminate()
    server.wait(10)


def test_a_shorter_caller_deadline_times_the_call_out_early(service):
    started = time.monotonic()
    reply = service("2")
    assert reply.status_code == 504 and time.monotonic() - started < 15
    assert "X-Request-Timeout-Seconds: 2s" in reply.json()["detail"]


def test_a_caller_cannot_lengthen_the_servers_limit(service):
    started = time.monotonic()
    assert service("1000", {"n": 60}).status_code == 504 and time.monotonic() - started < 50


def test_a_call_that_finishes_inside_the_caller_deadline_succeeds(service):
    assert service("10", {"n": 0}).json() == {"result": "done"}


@pytest.mark.parametrize("bad", ["abc", "0", "-3", "nan", "inf"])
def test_an_invalid_deadline_is_a_422(service, bad):
    assert service(bad).status_code == 422
