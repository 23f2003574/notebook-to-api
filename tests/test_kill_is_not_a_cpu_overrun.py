"""Only a child that used its CPU allowance is reported as over the CPU limit; a kill from outside is reported as such."""
import os
import signal
import threading
import time

import pytest

from backend.runtime import isolated_execution as ie

pytestmark = pytest.mark.skipif(not os.path.isdir("/proc"), reason="needs /proc")


def _sleep_a_while():
    time.sleep(20)


def _spin():
    while True:
        pass


def test_a_child_killed_from_outside_is_not_reported_as_a_cpu_overrun():
    def killer():
        for _ in range(200):
            if ie._ACTIVE:
                time.sleep(0.5)  # past the handshake
                os.kill(next(iter(ie._ACTIVE)), signal.SIGKILL)
                return
            time.sleep(0.02)

    thread = threading.Thread(target=killer)
    thread.start()
    with pytest.raises(ie.IsolatedExecutionError) as caught:
        ie.run_isolated(_sleep_a_while, timeout=30, cpu_limit_seconds=60)
    thread.join()
    text = str(caught.value)
    assert "CPU limit exceeded" not in text and "killed" in text and "outside" in text


def test_a_child_that_burns_its_cpu_allowance_is_still_reported_as_a_cpu_overrun():
    with pytest.raises(ie.IsolatedExecutionError, match="CPU limit exceeded"):
        ie.run_isolated(_spin, timeout=30, cpu_limit_seconds=1)
