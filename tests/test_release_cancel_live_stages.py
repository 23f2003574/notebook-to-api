"""Cancelling a release check reaches the live and SDK stages: a check waiting on a slow background task stops
within seconds, raises CompileCancelled, and leaves no service (or any process of its group) running."""
import os
import signal
import threading
import time

import pytest

from backend import compile_cancellation
from backend import release_check as rc
from tests.live_service import write_notebook

SLOW = ("import time\n\n# notebook-to-api: timeout 120\n# notebook-to-api: background\n"
        "def crawl(n: int) -> int:\n    time.sleep(60)\n    return n\n")


def _processes_under(folder):
    found = []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            if os.path.realpath(f"/proc/{pid}/cwd").startswith(str(folder)):
                found.append(int(pid))
        except OSError:
            continue
    return found


@pytest.mark.skipif(not os.path.isdir("/proc"), reason="needs /proc to find the service processes")
def test_cancelling_during_the_live_stage_stops_promptly_and_cleans_up(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_EXECUTION", "0")
    notebook = write_notebook(tmp_path / "nb.ipynb", SLOW)
    output = tmp_path / "out"
    stages, outcome = [], {}
    started = threading.Event()

    def on_stage(entry):
        stages.append(entry["stage"])

    def run():
        scope = compile_cancellation.install()
        outcome["scope"] = scope
        started.set()
        token = rc._ON_STAGE.set(on_stage)
        try:
            outcome["result"] = rc.release_check(str(notebook), str(output), live=True)
        except compile_cancellation.CompileCancelled:
            outcome["cancelled_at"] = time.monotonic()
        finally:
            rc._ON_STAGE.reset(token)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    started.wait(10)
    deadline = time.monotonic() + 300
    while not _processes_under(output) and time.monotonic() < deadline and worker.is_alive():
        time.sleep(0.2)
    assert _processes_under(output), f"the live service never started (stages {stages})"
    time.sleep(3)  # inside the live stage now, waiting on the 60 s task
    cancelled = time.monotonic()
    outcome["scope"].set()
    worker.join(30)
    assert not worker.is_alive() and "cancelled_at" in outcome, outcome
    assert outcome["cancelled_at"] - cancelled < 10
    leftover = _processes_under(output)
    for pid in leftover:
        os.kill(pid, signal.SIGKILL)
    assert leftover == []
