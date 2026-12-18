import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request

import nbformat
import pytest

from backend.compiler import compile_notebook

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX signals")

SOURCE = "import time\n\n# notebook-to-api: background\ndef slow(s: int) -> int:\n    time.sleep(s)\n    return s\n"
KEY = "shutdown-key"


def _start(tmp_path, grace):
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell(SOURCE)]
    nbformat.write(nb, str(tmp_path / "nb.ipynb"))
    out = tmp_path / "gsapp"
    compile_notebook(str(tmp_path / "nb.ipynb"), str(out))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    store = tmp_path / "tasks.json"
    env = dict(os.environ, NOTEBOOK_API_KEY=KEY, NOTEBOOK_API_TASK_STORE_PATH=str(store),
               NOTEBOOK_API_SHUTDOWN_GRACE_SECONDS=str(grace), PYTHONPATH=os.pathsep.join(sys.path))
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app:app", "--port", str(port), "--log-level", "warning"],
                            cwd=out, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(base + "/health", timeout=1)
            break
        except Exception:
            time.sleep(0.2)
    return proc, base, out, env


def _post(base, path, body):
    req = urllib.request.Request(base + path, json.dumps(body).encode(),
                                 {"X-API-Key": KEY, "Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=10))


def _saved(tmp_path, out, env):
    """Importing the app replays the task journal into a fresh snapshot (what a restart sees)."""
    subprocess.run([sys.executable, "-c", "import app"], cwd=out, env=env, timeout=60, check=True)
    saved = json.loads((tmp_path / "tasks.json").read_text())
    return saved.get("tasks") or saved


def _stop(proc):
    if proc.poll() is None:
        proc.kill()
    proc.wait()


def test_task_past_the_deadline_is_stopped_and_recorded_as_interrupted(tmp_path):
    proc, base, out, env = _start(tmp_path, 1)
    try:
        task_id = _post(base, "/slow", {"s": 40})["task_id"]
        time.sleep(1.5)
        began = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=20)
        assert time.monotonic() - began < 15  # the task alone would have run for 40 s
        record = _saved(tmp_path, out, env)[task_id]
        assert record["status"] == "failed" and record["interrupted_by_shutdown"] is True
        assert record["error"].startswith("interrupted_by_shutdown")
    finally:
        _stop(proc)


def test_task_that_finishes_inside_the_deadline_completes_normally(tmp_path):
    proc, base, out, env = _start(tmp_path, 20)
    try:
        task_id = _post(base, "/slow", {"s": 2})["task_id"]
        time.sleep(1)
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=20)
        record = _saved(tmp_path, out, env)[task_id]
        assert record["status"] == "completed" and record["result"] == 2
    finally:
        _stop(proc)


def test_idle_service_shuts_down_at_once(tmp_path):
    proc, base, out, env = _start(tmp_path, 20)
    try:
        began = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)
        assert time.monotonic() - began < 5
    finally:
        _stop(proc)


def test_restart_after_deadline_keeps_the_interrupted_record(tmp_path):
    proc, base, out, env = _start(tmp_path, 1)
    try:
        task_id = _post(base, "/slow", {"s": 40})["task_id"]
        time.sleep(1.5)
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=20)
    finally:
        _stop(proc)
    _saved(tmp_path, out, env)  # first restart
    record = _saved(tmp_path, out, env)[task_id]  # second restart: record unchanged, not re-marked
    assert record["status"] == "failed" and record["interrupted_by_shutdown"] is True
