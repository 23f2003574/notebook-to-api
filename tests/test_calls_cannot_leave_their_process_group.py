"""A call's processes cannot escape the kill that ends it: setsid() and setpgid() fail inside an isolated call."""
import os
import subprocess
import sys
import time
import uuid

import pytest

from backend.runtime import isolated_execution as ie

pytestmark = pytest.mark.skipif(not (hasattr(os, "killpg") and os.path.isdir("/proc")), reason="needs process groups and /proc")


def _detach(tag):
    try:
        subprocess.Popen([sys.executable, "-c", f"import time; time.sleep(60)  # {tag}"], start_new_session=True)
        return "detached"
    except (OSError, subprocess.SubprocessError):
        return "refused"


def _setpgid():
    try:
        os.setpgid(0, 0)
        return "moved"
    except OSError:
        return "refused"


def _linger(tag):
    subprocess.Popen([sys.executable, "-c", f"import time; time.sleep(60)  # {tag}"])  # same group: killed with the call
    return "left running"


def _tagged(tag):
    found = []
    for name in os.listdir("/proc"):
        if name.isdigit():
            try:
                with open(f"/proc/{name}/cmdline", "rb") as handle:
                    if tag.encode() in handle.read():
                        found.append(name)
            except OSError:
                pass
    return found


@pytest.fixture(params=["filter", "namespace"])
def mode(request, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_SIGNAL_ISOLATION", "1" if request.param == "namespace" else "filter")
    got = ie.run_isolated(lambda: ie._SIGNAL_MODE, timeout=30)
    if request.param == "namespace" and got != "namespace":
        pytest.skip(f"the PID namespace is not available here (signal mode: {got})")
    return request.param


def test_a_call_cannot_start_a_process_in_a_new_session_that_would_outlive_it(mode):
    tag = f"detach-{uuid.uuid4().hex}"
    assert ie.run_isolated(_detach, (tag,), timeout=30) == "refused"
    time.sleep(0.5)
    assert _tagged(tag) == []


def test_a_call_cannot_move_itself_to_another_process_group(mode):
    assert ie.run_isolated(_setpgid, timeout=30) == "refused"


def test_processes_a_call_leaves_running_are_killed_with_it(mode):
    tag = f"linger-{uuid.uuid4().hex}"
    assert ie.run_isolated(_linger, (tag,), timeout=30) == "left running"
    deadline = time.monotonic() + 10
    while _tagged(tag) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert _tagged(tag) == []


def test_the_opt_out_is_honoured(mode, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_ALLOW_DETACHED_PROCESSES", "1")
    tag = f"optout-{uuid.uuid4().hex}"
    try:
        assert ie.run_isolated(_detach, (tag,), timeout=30) == "detached"
    finally:
        for pid in _tagged(tag):
            try:
                os.kill(int(pid), 9)
            except OSError:
                pass
