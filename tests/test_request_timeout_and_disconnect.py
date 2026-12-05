"""A call nobody waits for must not keep an isolated child, or its execution slot, for ever."""
import json
import os
import socket
import subprocess
import sys
import time

import httpx
import pytest

from backend.compiler import compile_notebook_to_api

pytestmark = pytest.mark.skipif(not hasattr(os, "killpg"), reason="POSIX only")

SOURCE = "import time\ndef sleepy():\n    time.sleep(3600)\n    return 1\ndef quick():\n    return 2\n"
HEADERS = {"X-API-Key": "k"}


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def server(tmp_path):
    started = []

    def start(**env):
        nb = tmp_path / "n.ipynb"
        nb.write_text(json.dumps({"cells": [{"cell_type": "code", "metadata": {}, "execution_count": None, "outputs": [],
                                             "source": SOURCE}], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}))
        (tmp_path / "app_pkg").mkdir()
        compile_notebook_to_api(str(nb), str(tmp_path / "app_pkg" / "app.py"))
        port = _free_port()
        base = {k: v for k, v in os.environ.items() if not k.startswith("NOTEBOOK_API_")}
        base["NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS"] = "0"
        proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app_pkg.app:app", "--port", str(port)], cwd=tmp_path,
                                env={**base, "NOTEBOOK_API_KEY": "k", **env}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        started.append(proc)
        url = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                if httpx.get(url + "/health", headers=HEADERS, timeout=1).status_code == 200:
                    return url
            except httpx.HTTPError:
                time.sleep(0.2)
        raise AssertionError("the app did not start")

    yield start
    for proc in started:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()


def _active(url):
    return httpx.get(url + "/ready", headers=HEADERS, timeout=5).json()["isolation"]["active_executions"]


def _wait_idle(url, seconds=15):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if _active(url) == 0:
            return True
        time.sleep(0.2)
    return False


def test_the_default_request_timeout_is_on_with_isolation(server):
    url = server()
    assert httpx.get(url + "/ready", headers=HEADERS, timeout=5).json()["isolation"]["request_timeout_seconds"] == 300


def test_clients_that_disconnect_do_not_exhaust_the_execution_slots(server):
    url = server()
    for _ in range(10):  # more than the 8 slots: before this, 8 hung calls locked the app for good
        with pytest.raises(httpx.TimeoutException):
            httpx.post(url + "/sleepy", json={}, headers=HEADERS, timeout=1)
    assert _wait_idle(url), "abandoned calls still hold their execution slots"
    assert httpx.post(url + "/quick", json={}, headers=HEADERS, timeout=10).json() == {"result": 2}


def test_a_timed_out_call_is_answered_504_and_its_child_is_killed(server):
    url = server(NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS="1")
    response = httpx.post(url + "/sleepy", json={}, headers=HEADERS, timeout=15)
    assert response.status_code == 504
    assert _wait_idle(url)


def test_zero_still_disables_the_timeout(server):
    url = server(NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS="0")
    assert httpx.get(url + "/ready", headers=HEADERS, timeout=5).json()["isolation"]["request_timeout_seconds"] is None
