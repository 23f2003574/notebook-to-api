"""Plugin executions run in a child process: no process-wide patching, killed at the timeout, server threads unaffected."""
import builtins
import os
import threading
import time

import pytest

from backend.plugins.plugin_sandbox import (
    PluginSandbox, SandboxFilesystemViolationError, SandboxPolicy, SandboxResourceLimitExceededError, SandboxTimeoutError,
)


@pytest.fixture
def sandbox():
    return PluginSandbox()


def _spin():
    while True:
        pass


def test_open_is_never_patched_in_the_server_process(sandbox, tmp_path):
    original = builtins.open
    allowed = tmp_path / "ok"
    allowed.mkdir()
    sandbox.create("p", SandboxPolicy(timeout_seconds=5, allowed_paths=(str(allowed),)))
    seen = sandbox.execute("p", lambda: builtins.open is original)
    assert seen is False  # restricted inside the child...
    assert builtins.open is original  # ...and untouched here


def test_server_threads_read_files_freely_while_a_restricted_plugin_runs(sandbox, tmp_path):
    secret = tmp_path / "server.txt"
    secret.write_text("data")
    allowed = tmp_path / "ok"
    allowed.mkdir()
    sandbox.create("p", SandboxPolicy(timeout_seconds=3, allowed_paths=(str(allowed),)))
    errors, reads = [], []

    def server_thread():
        try:
            while not stop.is_set():
                reads.append(secret.read_text())
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    stop = threading.Event()
    t = threading.Thread(target=server_thread)
    t.start()
    with pytest.raises(SandboxTimeoutError):
        sandbox.execute("p", time.sleep, 30)
    stop.set()
    t.join()
    assert errors == [] and len(reads) > 10


def test_a_timed_out_plugin_is_killed_and_nothing_stays_installed(sandbox, tmp_path):
    original = builtins.open
    sandbox.create("p", SandboxPolicy(timeout_seconds=0.5, allowed_paths=(str(tmp_path),)))
    marker = tmp_path / "alive"

    def stuck():
        time.sleep(1.5)
        open(marker, "w").write("still running")

    with pytest.raises(SandboxTimeoutError):
        sandbox.execute("p", stuck)
    time.sleep(2)
    assert builtins.open is original and not marker.exists()  # the child was killed, it never finished
    sandbox.create("q", SandboxPolicy(timeout_seconds=5, allowed_paths=(str(tmp_path),)))  # no lock left behind
    assert sandbox.execute("q", lambda: 7) == 7


def test_filesystem_access_outside_the_allowlist_is_denied(sandbox, tmp_path):
    allowed = tmp_path / "ok"
    allowed.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("x")
    sandbox.create("p", SandboxPolicy(timeout_seconds=5, allowed_paths=(str(allowed),)))
    with pytest.raises(SandboxFilesystemViolationError):
        sandbox.execute("p", lambda: open(outside).read())
    assert sandbox.execute("p", lambda: (open(allowed / "f", "w").write("hi"), open(allowed / "f").read())[1]) == "hi"


def test_exceptions_propagate_with_their_type_and_repeated_calls_work(sandbox):
    sandbox.create("p")
    for i in range(5):
        assert sandbox.execute("p", lambda i=i: i * 2) == i * 2
    with pytest.raises(KeyError):
        sandbox.execute("p", lambda: {}["missing"])
    assert sandbox.status("p")["execution_count"] == 5


def test_an_unpicklable_result_is_reported_clearly(sandbox):
    sandbox.create("p")
    with pytest.raises(TypeError, match="cannot be returned"):
        sandbox.execute("p", lambda: threading.Lock())


def test_a_runaway_cpu_loop_is_stopped_by_the_limit(sandbox):
    sandbox.create("p", SandboxPolicy(timeout_seconds=20, max_cpu_seconds=0.5))
    began = time.monotonic()
    with pytest.raises(SandboxResourceLimitExceededError):
        sandbox.execute("p", _spin)
    assert time.monotonic() - began < 10


def test_plugin_side_effects_on_interpreter_state_do_not_leak(sandbox):
    sandbox.create("p")
    sandbox.execute("p", lambda: (os.environ.__setitem__("PLUGIN_LEAK", "1"), setattr(builtins, "plugin_leak", 1)))
    assert "PLUGIN_LEAK" not in os.environ and not hasattr(builtins, "plugin_leak")


def test_a_timeout_kills_subprocesses_the_plugin_started(tmp_path):
    import os
    import subprocess
    import time

    from backend.plugins.plugin_sandbox import PluginSandbox, SandboxPolicy, SandboxTimeoutError

    pid_file = tmp_path / "grandchild.pid"

    def spawn():
        child = subprocess.Popen(["sleep", "300"], start_new_session=False)
        pid_file.write_text(str(child.pid))
        time.sleep(60)

    sandbox = PluginSandbox()
    sandbox.create("p", SandboxPolicy(timeout_seconds=1))
    with pytest.raises(SandboxTimeoutError):
        sandbox.execute("p", spawn)
    pid = int(pid_file.read_text())
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    os.kill(pid, 9)
    pytest.fail("the plugin's subprocess outlived its timed-out call")
