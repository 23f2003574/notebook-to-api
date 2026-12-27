"""Only a child that used its CPU allowance is reported as over the CPU limit; a kill from outside is reported as such.
Run in both signal modes: the suite default (filter) and the production default (a PID namespace, whose intermediate
process turns the inner child's death into an exit code)."""
import os
import signal
import threading
import time

import pytest

from backend.runtime import isolated_execution as ie

pytestmark = pytest.mark.skipif(not os.path.isdir("/proc"), reason="needs /proc")


@pytest.fixture(params=["filter", "namespace"])
def mode(request, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_SIGNAL_ISOLATION", "1" if request.param == "namespace" else "filter")
    got = ie.run_isolated(_signal_mode, timeout=30)
    if request.param == "namespace" and got != "namespace":
        pytest.skip(f"the PID namespace is not available here (signal mode: {got})")  # visible, never a silent pass
    return request.param


def _signal_mode():
    return ie._SIGNAL_MODE


def _sleep_a_while():
    time.sleep(8)


def _spin():
    while True:
        pass


def _started(pid):
    with open(f"/proc/{pid}/stat") as fh:
        return int(fh.read().rsplit(")", 1)[1].split()[19])


def _kill_the_running_call():
    for _ in range(200):
        with ie._ACTIVE_LOCK:
            pids = list(ie._ACTIVE)
        if pids:
            time.sleep(0.5)  # past the handshake
            with ie._ACTIVE_LOCK:
                pids = list(ie._ACTIVE)
            try:
                os.kill(min(pids, key=_started), signal.SIGKILL)  # the oldest call is the long sleeper
            except (ValueError, ProcessLookupError):
                pass
            return
        time.sleep(0.02)


def test_a_child_killed_from_outside_is_not_reported_as_a_cpu_overrun(mode):
    thread = threading.Thread(target=_kill_the_running_call)
    thread.start()
    with pytest.raises(ie.IsolatedExecutionError) as caught:
        ie.run_isolated(_sleep_a_while, timeout=30, cpu_limit_seconds=60)
    thread.join()
    assert "CPU limit exceeded" not in str(caught.value) and "killed" in str(caught.value)


def test_outside_kills_with_other_calls_running_are_never_called_cpu_overruns(mode):
    texts = []

    def other_calls():
        for _ in range(5):
            try:
                ie.run_isolated(time.sleep, (0.2,), timeout=30)
            except ie.IsolatedExecutionError:
                pass

    helper = threading.Thread(target=other_calls)
    helper.start()
    for _ in range(4):
        thread = threading.Thread(target=_kill_the_running_call)
        thread.start()
        try:
            ie.run_isolated(_sleep_a_while, timeout=30, cpu_limit_seconds=60)
        except ie.IsolatedExecutionError as exc:
            texts.append(str(exc))
        thread.join()
    helper.join()
    assert texts and not [t for t in texts if "CPU limit exceeded" in t], texts


def test_a_child_that_burns_its_cpu_allowance_is_reported_as_a_cpu_overrun(mode):
    with pytest.raises(ie.IsolatedExecutionError, match="CPU limit exceeded"):
        ie.run_isolated(_spin, timeout=30, cpu_limit_seconds=1)
