"""An isolated notebook call must not be able to signal the server, a concurrent call or an unrelated process, while
still managing its own subprocesses and being cleaned up on timeout. Probes use real signals against sacrificial
processes; the server itself is only ever probed with signal 0."""
import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from backend.runtime import isolated_execution as ie
from backend.runtime.isolated_execution import IsolatedExecutionError, run_isolated

pytestmark = pytest.mark.skipif(not (sys.platform.startswith("linux") and os.path.isdir("/proc")), reason="needs Linux")


@pytest.fixture(autouse=True)
def _namespace_mode(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_SIGNAL_ISOLATION", "1")
    ie._SIGNAL_CACHE.clear()
    yield
    ie._SIGNAL_CACHE.clear()


def _namespace_available():
    return ie.signal_isolation_status(force=True)["mode"] == "namespace"


def _try_kill(pid, sig):
    try:
        os.kill(pid, sig)
        return "delivered"
    except OSError as exc:
        return type(exc).__name__


def _attack_server(server_pid):
    return {"signal0": _try_kill(server_pid, 0), "parent_term": _try_kill(os.getppid(), 0) if os.getppid() > 1 else "none",
            "broadcast": _try_kill(-1, 0), "init": _try_kill(1, 0)}


def _no_namespace(monkeypatch):
    monkeypatch.setattr(ie, "_enter_pid_namespace", lambda: False)


@pytest.fixture
def sacrificial():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    yield proc
    proc.kill()
    proc.wait()


def test_status_proves_the_server_is_unreachable():
    status = ie.signal_isolation_status(force=True)
    assert status["state"] == "verified" and status["verified"] is True
    assert status["mode"] in ("namespace", "seccomp")
    assert status["protects_sibling_calls"] is (status["mode"] == "namespace")


def test_child_cannot_reach_the_server_or_broadcast():
    result = run_isolated(_attack_server, (os.getpid(),), timeout=30)
    assert result["signal0"] != "delivered"
    assert result["broadcast"] != "delivered"
    # (pid 1 is the call itself inside its namespace, so it is only checked for the seccomp filter below)


def test_child_cannot_signal_an_unrelated_process(sacrificial):
    def attack(pid):
        return _try_kill(pid, signal.SIGKILL)

    outcome = run_isolated(attack, (sacrificial.pid,), timeout=30)
    time.sleep(0.2)
    if ie.signal_isolation_status()["mode"] == "namespace":
        assert outcome != "delivered" and sacrificial.poll() is None
    else:  # the filter protects the server; unrelated processes are guarded by identity, not by this boundary
        assert outcome in ("delivered", "PermissionError")


def _victim():
    time.sleep(4)
    return "victim finished"


def _sweep():
    me, killed = os.getpid(), []
    for entry in os.listdir("/proc"):
        if entry.isdigit() and int(entry) != me and _try_kill(int(entry), signal.SIGKILL) == "delivered":
            killed.append(int(entry))
    return killed


def test_concurrent_call_cannot_kill_its_sibling():
    if not _namespace_available():
        pytest.skip("sibling protection needs a PID namespace on this host")
    seen = {}

    def run_victim():
        seen["v"] = run_isolated(_victim, timeout=30)

    thread = threading.Thread(target=run_victim)
    thread.start()
    time.sleep(1.0)
    run_isolated(_sweep, timeout=30)
    thread.join()
    assert seen["v"] == "victim finished"


def _own_subprocess():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    proc.terminate()
    return proc.wait(timeout=10)


def test_child_can_still_terminate_its_own_subprocess():
    assert run_isolated(_own_subprocess, timeout=30) == -signal.SIGTERM


def test_seccomp_fallback_blocks_server_and_broadcast_but_not_own_subprocesses(monkeypatch):
    _no_namespace(monkeypatch)
    result = run_isolated(_attack_server, (os.getpid(),), timeout=30)
    assert result["signal0"] == "PermissionError" and result["broadcast"] == "PermissionError"
    assert result["init"] == "PermissionError"
    assert run_isolated(_own_subprocess, timeout=30) == -signal.SIGTERM


def test_seccomp_fallback_is_reported_as_not_protecting_siblings(monkeypatch):
    _no_namespace(monkeypatch)
    status = ie.signal_isolation_status(force=True)
    assert status["mode"] == "seccomp" and status["protects_sibling_calls"] is False and status["verified"] is True
    monkeypatch.undo()
    ie.signal_isolation_status(force=True)


def test_strict_mode_refuses_to_run_notebook_code_without_a_boundary(monkeypatch, tmp_path):
    _no_namespace(monkeypatch)
    monkeypatch.setattr(ie, "_install_seccomp", lambda program: False)
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_REQUIRE_SIGNAL_ISOLATION", "1")
    marker = tmp_path / "ran"

    def notebook():
        marker.write_text("x")
        return "ran"

    with pytest.raises(IsolatedExecutionError, match="signal isolation"):
        run_isolated(notebook, timeout=30)
    assert not marker.exists()
    with pytest.raises(IsolatedExecutionError):
        ie.check_isolation_for_startup()
    assert ie.signal_isolation_status(force=True)["state"] == "failed"


def test_opt_out_is_reported_and_conflicts_with_requiring_it(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_SIGNAL_ISOLATION", "0")
    assert ie.signal_isolation_status(force=True)["state"] == "disabled"
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_REQUIRE_SIGNAL_ISOLATION", "1")
    with pytest.raises(IsolatedExecutionError, match="conflicts"):
        ie.isolate_signals()


def _spawn_and_hang(tag):
    subprocess.Popen([sys.executable, "-c", "import time,sys; time.sleep(60)", tag])
    time.sleep(60)


def test_timeout_still_removes_the_namespace_and_its_descendants():
    tag = f"sigiso-{os.getpid()}-{time.time_ns()}"
    with pytest.raises(ie.IsolatedExecutionTimeout):
        run_isolated(_spawn_and_hang, (tag,), timeout=2)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        left = [p for p in os.listdir("/proc") if p.isdigit() and tag.encode() in _cmdline(p)]
        if not left:
            break
        time.sleep(0.2)
    assert not left


def _cmdline(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            return fh.read()
    except OSError:
        return b""
