"""The resident-memory watchdog bounds a call even where RLIMIT_AS does not, and readiness reports what is enforced."""
import os
import time

import pytest

from backend.runtime import isolated_execution as ie
from backend.runtime.isolated_execution import IsolatedExecutionError, memory_enforcement_status, run_isolated

pytestmark = pytest.mark.skipif(not (hasattr(os, "killpg") and os.path.isdir("/proc")), reason="needs /proc and process groups")


def _hog_then_hang(mb):
    import subprocess
    subprocess.Popen(["sleep", "31.417"])
    block = b"x" * (mb * 2**20)  # written, so resident
    time.sleep(20)
    return len(block)


def _use(mb):
    block = b"x" * (mb * 2**20)
    return len(block)


def test_child_past_its_resident_budget_is_killed_and_the_server_survives():
    started = time.monotonic()
    with pytest.raises(IsolatedExecutionError, match="memory limit exceeded"):
        run_isolated(_hog_then_hang, args=(300,), timeout=30, rss_headroom_mb=100)
    assert time.monotonic() - started < 15
    assert ie._ACTIVE == {}
    assert run_isolated(_use, args=(1,), timeout=20, rss_headroom_mb=100) == 2**20  # the server still runs calls


def test_workload_within_the_budget_succeeds():
    assert run_isolated(_use, args=(60,), timeout=30, rss_headroom_mb=400) == 60 * 2**20


def test_environment_headroom_is_the_default_budget(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB", "0")
    assert run_isolated(_use, args=(150,), timeout=30) == 150 * 2**20  # disabled: no watchdog
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB", "80")
    with pytest.raises(IsolatedExecutionError, match="memory limit exceeded"):
        run_isolated(_hog_then_hang, args=(300,), timeout=30)


def test_no_process_survives_the_kill():
    with pytest.raises(IsolatedExecutionError):
        run_isolated(_hog_then_hang, args=(300,), timeout=30, rss_headroom_mb=100)
    for _ in range(50):  # a killed process takes a moment to leave the table on a loaded machine
        leftovers = [p for p in os.listdir("/proc") if p.isdigit() and b"sleep\x0031.417" in _cmdline(p)]
        if not leftovers:
            break
        time.sleep(0.1)
    assert leftovers == []


def _cmdline(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            return fh.read()
    except OSError:
        return b""


def test_status_distinguishes_configured_supported_and_enforced():
    off = memory_enforcement_status({"NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB": "0"})
    assert off["enforced"] is False and off["configured"] is None and off["headroom_mb"] is None
    on = memory_enforcement_status({"NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB": "512"})
    assert on["headroom_mb"] == 512 and on["mechanisms"]["rss_watchdog"] is True and on["enforced"] is True
    absolute = memory_enforcement_status({"NOTEBOOK_API_ISOLATE_MEMORY_LIMIT_MB": "900", "NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB": "0"})
    assert absolute["configured"] == 900 and absolute["mechanisms"]["rss_watchdog"] is False


def test_status_is_honest_when_the_platform_cannot_measure(monkeypatch):
    monkeypatch.setattr(ie, "_group_rss_mb", lambda pgid: None)
    monkeypatch.setattr(ie.sys, "platform", "darwin")
    status = memory_enforcement_status({"NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB": "512"})
    assert status["enforced"] is False and status["headroom_mb"] == 512
