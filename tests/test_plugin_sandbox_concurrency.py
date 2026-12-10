"""Plugin executions are admission-controlled; replies and queue waits are bounded and capacity always recovers."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from backend.plugins.plugin_sandbox import PluginSandbox, SandboxBusyError, SandboxPolicy, SandboxProtocolError, SandboxTimeoutError


def _box(monkeypatch, limit=2, wait="0.2", timeout=10):
    monkeypatch.setenv("NOTEBOOK_API_PLUGIN_MAX_CONCURRENT", str(limit))
    monkeypatch.setenv("NOTEBOOK_API_PLUGIN_QUEUE_WAIT_SECONDS", wait)
    box = PluginSandbox()
    box.create("p", SandboxPolicy(timeout_seconds=timeout))
    return box


def test_load_beyond_limit_is_rejected_then_capacity_recovers(monkeypatch):
    box = _box(monkeypatch)
    started = threading.Barrier(3)

    def slow():
        time.sleep(1.5)
        return "done"

    def run(_):
        try:
            started.wait(2)
        except threading.BrokenBarrierError:
            pass
        try:
            return box.execute("p", slow)
        except SandboxBusyError:
            return "busy"

    with ThreadPoolExecutor(3) as pool:
        results = sorted(pool.map(run, range(3)))
    assert results.count("busy") >= 1 and results.count("done") >= 1
    assert box.stats()["running"] == 0 and box.stats()["waiting"] == 0 and box.stats()["rejected"] >= 1
    assert box.execute("p", lambda: 1) == 1  # slots were released


def test_slots_released_after_failure_and_timeout(monkeypatch):
    box = _box(monkeypatch, limit=1, wait="0.1", timeout=1)
    for _ in range(3):
        with pytest.raises(ValueError):
            box.execute("p", lambda: (_ for _ in ()).throw(ValueError("x")))
        with pytest.raises(SandboxTimeoutError):
            box.execute("p", lambda: time.sleep(30))
    assert box.execute("p", lambda: "ok") == "ok"
    assert box.stats()["running"] == 0


def test_queue_wait_is_bounded_by_the_call_deadline(monkeypatch):
    box = _box(monkeypatch, limit=1, wait="30", timeout=10)
    box.create("q", SandboxPolicy(timeout_seconds=1))
    holder = threading.Thread(target=lambda: box.execute("p", lambda: time.sleep(3)))
    holder.start()
    time.sleep(0.2)
    began = time.monotonic()
    with pytest.raises(SandboxBusyError):
        box.execute("q", lambda: 1)
    assert time.monotonic() - began < 1.5
    holder.join()


def test_oversized_reply_rejected(monkeypatch):
    monkeypatch.setattr("backend.plugins.plugin_sandbox.MAX_REPLY_BYTES", 2048)
    box = _box(monkeypatch)
    with pytest.raises(SandboxProtocolError):
        box.execute("p", lambda: "x" * 100000)
    assert box.execute("p", lambda: "small") == "small"


def test_repeated_stress_leaves_no_children(monkeypatch):
    import multiprocessing

    box = _box(monkeypatch, limit=3, wait="5")
    with ThreadPoolExecutor(6) as pool:
        assert sum(pool.map(lambda i: box.execute("p", lambda: i), range(20))) == sum(range(20))
    assert multiprocessing.active_children() == [] or all(not c.is_alive() for c in multiprocessing.active_children())
    assert box.stats()["running"] == 0 and box.stats()["completed"] == 20
