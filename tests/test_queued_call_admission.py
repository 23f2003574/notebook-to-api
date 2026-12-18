import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import nbformat
import pytest

from backend.compiler import compile_notebook

SOURCE = "import time\n\ndef slow(s: float) -> float:\n    time.sleep(s)\n    return s\n\n# notebook-to-api: background\ndef bg(s: float) -> float:\n    time.sleep(s)\n    return s\n"
KEY = "q-key"


@pytest.fixture
def server(tmp_path):
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell(SOURCE, id="c1")]
    nbformat.write(nb, str(tmp_path / "nb.ipynb"))
    compile_notebook(str(tmp_path / "nb.ipynb"), str(tmp_path / "qapp"))
    procs = []

    def start(queued):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        env = dict(os.environ, NOTEBOOK_API_KEY=KEY, NOTEBOOK_API_MAX_CONCURRENT_CALLS="1", NOTEBOOK_API_MAX_QUEUED_CALLS=queued,
                   NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS="60", PYTHONPATH=os.pathsep.join(sys.path))
        proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app:app", "--port", str(port), "--log-level", "warning"],
                                cwd=tmp_path / "qapp", env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        procs.append(proc)
        base = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                urllib.request.urlopen(base + "/health", timeout=1)
                return base
            except Exception:
                time.sleep(0.2)
        raise RuntimeError("server did not start")

    yield start
    for proc in procs:
        proc.kill()
        proc.wait()


def _post(base, path, body):
    req = urllib.request.Request(base + path, json.dumps(body).encode(), {"X-API-Key": KEY, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, json.load(r)
    except urllib.error.HTTPError as err:
        return err.code, {k.lower(): v for k, v in err.headers.items()}, json.load(err)


def _burst(base, count, seconds):
    results = []
    threads = [threading.Thread(target=lambda: results.append(_post(base, "/slow", {"s": seconds}))) for _ in range(count)]
    for t in threads:
        t.start()
        time.sleep(0.2)
    for t in threads:
        t.join(60)
    return results


def test_requests_beyond_the_queue_limit_are_refused_at_once(server):
    base = server("1")
    began = time.monotonic()
    results = _burst(base, 4, 1.5)
    assert sorted(r[0] for r in results) == [200, 200, 503, 503]
    status, headers, body = next(r for r in results if r[0] == 503)
    assert headers["retry-after"] == "1" and "NOTEBOOK_API_MAX_QUEUED_CALLS" in body["detail"]
    assert headers["x-error-category"] == "unavailable"
    assert _post(base, "/slow", {"s": 0})[0] == 200  # the counter returned to zero
    assert time.monotonic() - began < 30


def test_default_zero_keeps_the_unbounded_queue(server):
    assert sorted(r[0] for r in _burst(server("0"), 3, 0.8)) == [200, 200, 200]


def test_background_tasks_are_not_counted_against_the_queue(server):
    base = server("1")
    ids = [_post(base, "/bg", {"s": 0.3})[2]["task_id"] for _ in range(4)]
    deadline = time.time() + 30
    states = []
    while time.time() < deadline:
        states = []
        for i in ids:
            req = urllib.request.Request(f"{base}/tasks/{i}", headers={"X-API-Key": KEY})
            states.append(json.load(urllib.request.urlopen(req, timeout=10))["status"])
        if all(s == "completed" for s in states):
            break
        time.sleep(0.3)
    assert states == ["completed"] * 4
