"""Live acceptance of the background-task lifecycle against a real uvicorn process: a task completes, an in-flight
one is cancelled, a failing one is retried, task records survive kill -9 with a store path, and a finished task can
be deleted. Nothing needs Docker or the network."""
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

requests = pytest.importorskip("requests")

ROOT = Path(__file__).resolve().parent.parent
KEY = "task-lifecycle-key-0123456789"
CELLS = [
    "# notebook-to-api: background\ndef slow(n: int = 1) -> str:\n    import time\n    time.sleep(n)\n    return 'done'\n",
    "# notebook-to-api: background\ndef fail(x: int = 1) -> int:\n    raise ValueError('nope')\n",
]
H = {"X-API-Key": KEY}


def _start(app_dir, store):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "app:app", "--port", str(port)], cwd=str(app_dir),
                              env=dict(os.environ, PYTHONPATH=str(ROOT), NOTEBOOK_API_KEY=KEY, NOTEBOOK_API_TASK_STORE_PATH=str(store),
                                       NOTEBOOK_API_ISOLATE_EXECUTION="1"),
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(80):
        try:
            socket.create_connection(("127.0.0.1", port), 0.5).close()
            return server, f"http://127.0.0.1:{port}"
        except OSError:
            time.sleep(0.5)
    server.kill()
    raise AssertionError("the generated service did not start")


def _wait(url, task_id, states, seconds=30):
    deadline = time.time() + seconds
    while time.time() < deadline:
        record = requests.get(f"{url}/tasks/{task_id}", headers=H, timeout=10).json()
        if record["status"] in states:
            return record
        time.sleep(0.2)
    raise AssertionError(f"task {task_id} never reached {states}; last {record}")


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    base = tmp_path_factory.mktemp("tasklife")
    (base / "nb.ipynb").write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": c} for c in CELLS]}))
    compiled = subprocess.run([sys.executable, "-m", "backend.cli", "compile", str(base / "nb.ipynb"), "--output", "app", "--no-resolve-versions"],
                              cwd=str(base), env=dict(os.environ, PYTHONPATH=str(ROOT)), capture_output=True, text=True, timeout=240)
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr
    return base


def test_the_task_lifecycle_end_to_end(project):
    store = project / "tasks.json"
    server, url = _start(project / "app", store)
    try:
        # completes
        task = requests.post(f"{url}/slow", json={"n": 0}, headers=H, timeout=10).json()["task_id"]
        done = _wait(url, task, {"completed", "failed"})
        assert done["status"] == "completed" and done["result"] == "done"

        # a failing task ends as failed with a reason, and retry makes a new attempt that fails the same way
        failing = requests.post(f"{url}/fail", json={}, headers=H, timeout=10).json()["task_id"]
        failed = _wait(url, failing, {"failed", "completed"})
        assert failed["status"] == "failed" and "nope" in json.dumps(failed)
        retry = requests.post(f"{url}/tasks/{failing}/retry", headers=H, timeout=10)
        assert retry.status_code == 200, retry.text

        # an in-flight task is cancelled and stays cancelled
        long = requests.post(f"{url}/slow", json={"n": 30}, headers=H, timeout=10).json()["task_id"]
        _wait(url, long, {"processing"})
        assert requests.post(f"{url}/tasks/{long}/cancel", headers=H, timeout=10).status_code == 200
        assert _wait(url, long, {"cancelled"})["status"] == "cancelled"

        # the counters add up
        listing = requests.get(f"{url}/tasks", headers=H, timeout=10).json()
        assert listing["completed_tasks"] >= 1 and listing["failed_tasks"] >= 1 and listing["cancelled_tasks"] >= 1
        assert store.is_file()

        # kill -9: the finished records come back after a restart
        os.kill(server.pid, signal.SIGKILL)
        server.wait(10)
        server, url = _start(project / "app", store)
        assert _wait(url, task, {"completed"}, seconds=10)["result"] == "done"
        assert _wait(url, long, {"cancelled"}, seconds=10)["status"] == "cancelled"

        # a finished task can be deleted, then it is gone
        assert requests.delete(f"{url}/tasks/{task}", headers=H, timeout=10).status_code == 200
        assert requests.get(f"{url}/tasks/{task}", headers=H, timeout=10).status_code == 404
    finally:
        server.kill()  # a cancelled sleeping task still holds a graceful shutdown open
        server.wait(10)


def test_an_unknown_task_cannot_be_cancelled_retried_or_deleted(project):
    server, url = _start(project / "app", project / "tasks-2.json")
    try:
        for method, path in (("post", "/tasks/nope/cancel"), ("post", "/tasks/nope/retry"), ("delete", "/tasks/nope")):
            assert getattr(requests, method)(url + path, headers=H, timeout=10).status_code == 404, path
    finally:
        server.kill()  # a cancelled sleeping task still holds a graceful shutdown open
        server.wait(10)
