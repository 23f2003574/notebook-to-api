"""Every way the kernel boundary can fail to install must fail closed when the deployment requires it, and say so (not
claim protection) when it does not. The kernel is replaced by a fake libc so the real process is never confined."""
import os
import signal
import socket
import subprocess
import sys
import time

import pytest

from backend.runtime import isolated_execution as ie
from backend.runtime.isolated_execution import IsolatedExecutionError

NET = {"NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK": "1"}
NET_SOFT = {"NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK": "0"}
FS = {"NOTEBOOK_API_ISOLATE_RESTRICT_READS": "1", "NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN": "1"}
FS_SOFT = {"NOTEBOOK_API_ISOLATE_RESTRICT_READS": "1", "NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN": "0"}

linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux kernel interfaces")


def _ruleset_fd(*args):
    """The Landlock version probe passes size 0 flags 1 and must answer >= 1; creating a ruleset answers a real fd."""
    return 1 if args[1] == 0 else os.open(os.devnull, os.O_RDONLY)


class FakeLibc:
    """prctl results, and syscall results by syscall number (Landlock 444 create, 445 add rule, 446 enforce)."""

    def __init__(self, prctl=0, syscalls=None):
        self._prctl, self._syscalls, self.calls = prctl, syscalls or {}, []

    def prctl(self, *args):
        self.calls.append(("prctl", args[:2]))
        return self._prctl

    def syscall(self, number, *args):
        self.calls.append(("syscall", number))
        value = self._syscalls.get(number, 0)
        return value(*args) if callable(value) else value


@pytest.fixture
def libc(monkeypatch):
    def install(fake, machine="x86_64"):
        import ctypes
        import platform

        monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: fake)
        monkeypatch.setattr(platform, "machine", lambda: machine)
        return fake
    return install


@linux
def test_a_refused_no_new_privs_fails_closed_when_the_network_block_is_required(libc):
    libc(FakeLibc(prctl=-1))
    with pytest.raises(IsolatedExecutionError, match="no_new_privs"):
        ie.block_network(dict(NET))
    assert ie.block_network(dict(NET_SOFT)) is False


@linux
def test_a_refused_seccomp_filter_fails_closed_or_reports_not_blocked(libc):
    class Refusing(FakeLibc):
        def prctl(self, option, *args):
            return 0 if option == 38 else -1

    libc(Refusing())
    with pytest.raises(IsolatedExecutionError, match="seccomp filter was refused"):
        ie.block_network(dict(NET))
    assert ie.block_network(dict(NET_SOFT)) is False


@linux
def test_an_unsupported_architecture_cannot_claim_a_network_block(libc):
    libc(FakeLibc(), machine="mips")
    with pytest.raises(IsolatedExecutionError, match="unsupported"):
        ie.block_network(dict(NET))
    assert ie.block_network(dict(NET_SOFT)) is False


@linux
def test_a_filter_that_does_not_actually_stop_sockets_is_refused(libc):
    libc(FakeLibc())  # the "kernel" accepts the filter, but the real socket call below still works
    with pytest.raises(IsolatedExecutionError, match="still open"):
        ie.block_network({})
    assert socket.socket(socket.AF_INET).close() is None  # and this process was never confined


def test_allowing_the_network_while_requiring_its_block_is_contradictory():
    with pytest.raises(IsolatedExecutionError, match="conflicts"):
        ie.block_network({**NET, "NOTEBOOK_API_ISOLATE_ALLOW_NETWORK": "1"})
    assert ie.block_network({**NET_SOFT, "NOTEBOOK_API_ISOLATE_ALLOW_NETWORK": "1"}) is False


@linux
@pytest.mark.parametrize("syscalls,reason", [
    ({444: 0}, "not available"),            # version probe < 1: no Landlock in this kernel
    ({444: lambda *a: 1 if a[1] == 0 else -1}, "could not be created"),
    ({444: _ruleset_fd, 445: -1}, "add rule"),
    ({444: _ruleset_fd, 445: 0, 446: -1}, "could not be enforced"),
])
def test_landlock_failures_fail_closed_when_required_and_restrict_nothing_otherwise(libc, syscalls, reason):
    libc(FakeLibc(syscalls=syscalls))
    with pytest.raises(IsolatedExecutionError, match="cannot restrict"):
        ie.restrict_filesystem(dict(FS))
    libc(FakeLibc(syscalls=syscalls))
    assert ie.restrict_filesystem(dict(FS_SOFT)) == []


@linux
def test_an_unsupported_architecture_cannot_claim_a_read_restriction(libc):
    libc(FakeLibc(syscalls={444: 5}), machine="s390x")
    with pytest.raises(IsolatedExecutionError, match="not available"):
        ie.restrict_filesystem(dict(FS))


def test_reads_are_not_restricted_unless_asked():
    assert ie.restrict_filesystem({}) == []


@linux
def test_status_reports_landlock_as_unavailable_rather_than_enforced(libc):
    libc(FakeLibc(syscalls={444: 0}))
    assert ie.landlock_available() is False
    assert ie.isolation_status({"NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN": "1"})["landlock_available"] is False


@linux
def test_killing_a_process_group_takes_its_grandchildren_with_it():
    script = "import subprocess,sys,time;subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);time.sleep(60)"
    leader = subprocess.Popen([sys.executable, "-c", script], start_new_session=True)
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and len(ie._live_group_members(leader.pid) or []) < 2:
            time.sleep(0.05)
        assert len(ie._live_group_members(leader.pid)) >= 2
        assert ie._kill_process_group(leader.pid, wait_seconds=5.0) is True
        leader.wait(5)
        assert ie._live_group_members(leader.pid) == []
    finally:
        if leader.poll() is None:
            os.killpg(leader.pid, signal.SIGKILL)


def test_killing_a_group_that_is_gone_or_unknown_is_harmless():
    assert ie._kill_process_group(None) is True  # nothing to kill means nothing is left running
    assert ie._kill_process_group(2**22 + 12345, wait_seconds=0.1) is True
