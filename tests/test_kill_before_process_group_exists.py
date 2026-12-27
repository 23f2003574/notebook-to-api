"""A call that ends before its child has created its own process group must still leave nothing running."""
import os
import threading
import time
import uuid

import pytest

from backend.runtime import isolated_execution as ie
from tests.test_process_group_stress import _gone, _tagged, _with_descendants

pytestmark = pytest.mark.skipif(not (hasattr(os, "killpg") and os.path.isdir("/proc")), reason="needs process groups and /proc")


@pytest.mark.parametrize("how", ["timeout", "cancel"])
def test_child_that_creates_its_group_after_the_kill_leaves_nothing(monkeypatch, how):
    tag = f"pglate-{uuid.uuid4().hex}"
    real_setsid, real_kill = os.setsid, ie._kill_process_group

    def slow_setsid():
        time.sleep(0.5)
        return real_setsid()

    def kill_then_pause(pid, wait_seconds=0.0):
        result = real_kill(pid, wait_seconds)
        time.sleep(1.5)  # the child creates its group and starts descendants in this gap
        return result

    monkeypatch.setattr(os, "setsid", slow_setsid)
    monkeypatch.setattr(ie, "_kill_process_group", kill_then_pause)
    event = threading.Event()
    if how == "cancel":
        threading.Timer(0.1, event.set).start()
    expected = ie.IsolatedExecutionTimeout if how == "timeout" else ie.IsolatedExecutionCancelled
    with pytest.raises(expected):
        ie.run_isolated(_with_descendants, (tag, "hang", 2), timeout=0.1 if how == "timeout" else 30, cancel_event=event)
    assert _gone(tag, patience=3), f"still running: {_tagged(tag)}"
    assert ie._ACTIVE == {}
