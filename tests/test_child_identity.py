"""When the server is root, every isolated call becomes an unprivileged user of its own, with or without a process cap."""
import os
import sys
import threading
import time

import pytest

from backend.runtime import isolated_execution as ie
from backend.runtime.isolated_execution import IsolatedExecutionError, IsolatedExecutionTimeout, run_isolated

pytestmark = pytest.mark.skipif(not (sys.platform.startswith("linux") and hasattr(os, "geteuid") and os.geteuid() == 0),
                                reason="the privilege drop only applies to a root server")


def _who():
    try:
        os.setuid(0)
        regained = True
    except OSError:
        regained = False
    return {"uid": os.getuid(), "euid": os.geteuid(), "gid": os.getgid(), "groups": os.getgroups(), "regained": regained}


def test_child_is_not_root_without_a_process_cap():
    seen = run_isolated(_who, timeout=30)
    assert seen["uid"] >= ie._CALL_UID_BASE and seen["euid"] == seen["uid"] and seen["gid"] == seen["uid"]
    assert seen["groups"] == [] and seen["regained"] is False


def test_child_is_not_root_with_a_process_cap():
    seen = run_isolated(_who, timeout=30, max_child_processes=64)
    assert seen["uid"] >= ie._CALL_UID_BASE and seen["regained"] is False


def _hold():
    time.sleep(2)
    return os.getuid()


def test_concurrent_calls_get_distinct_identities():
    results = []
    threads = [threading.Thread(target=lambda: results.append(run_isolated(_hold, timeout=30))) for _ in range(3)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(results) == 3 and len(set(results)) == 3 and all(uid >= ie._CALL_UID_BASE for uid in results)


def test_opt_out_is_honoured_and_reported_as_root(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES", "0")
    assert run_isolated(_who, timeout=30)["uid"] == 0
    status = ie.child_identity_status(force=True)
    assert status["state"] == "root" and status["verified"] is False


def test_status_proves_the_per_call_identity():
    status = ie.child_identity_status(force=True)
    assert status["state"] == "per_call_user" and status["verified"] is True and status["server_uid"] == 0
    assert status["child_uid"] >= ie._CALL_UID_BASE


def test_fails_closed_without_the_capability_and_runs_no_notebook_code(monkeypatch, tmp_path):
    monkeypatch.setattr(ie, "can_drop_privileges", lambda environ=None: False)
    marker = tmp_path / "ran"

    def notebook():
        marker.write_text("x")

    with pytest.raises(IsolatedExecutionError, match="refusing to run notebook code as root"):
        run_isolated(notebook, timeout=30)
    assert not marker.exists()
    assert ie.child_identity_status(force=True)["state"] == "failed"


def _hang():
    time.sleep(60)


def test_timeout_still_cleans_up_a_dropped_child():
    with pytest.raises(IsolatedExecutionTimeout):
        run_isolated(_hang, timeout=1.5)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and [p for p in os.listdir("/proc") if p.isdigit() and _uid_of(p) >= ie._CALL_UID_BASE]:
        time.sleep(0.1)
    assert not [p for p in os.listdir("/proc") if p.isdigit() and _uid_of(p) >= ie._CALL_UID_BASE]


def _uid_of(pid):
    try:
        return os.stat(f"/proc/{pid}").st_uid
    except OSError:
        return -1
