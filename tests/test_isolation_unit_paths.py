"""Branches of the identity and signal-isolation code that real children only reach as root or with user namespaces, so an
unprivileged CI runner never runs them. Exercised here with the kernel-facing calls replaced."""
import os

import pytest

from backend.runtime import isolated_execution as ie


@pytest.fixture(autouse=True)
def _fresh_caches(monkeypatch):
    monkeypatch.setattr(ie, "_IDENTITY_CACHE", {})
    monkeypatch.setattr(ie, "_SIGNAL_CACHE", {})
    monkeypatch.setattr(ie, "_SIGNAL_MODE", "none")


def _as_root(monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 0)


def test_no_drop_unless_root_and_enabled(monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    assert ie.drop_to_call_user(7) is None
    _as_root(monkeypatch)
    assert ie.drop_to_call_user(7, {"NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES": "0"}) is None


def test_root_becomes_a_per_call_uid(monkeypatch):
    _as_root(monkeypatch)
    dropped = []
    monkeypatch.setattr(ie, "can_drop_privileges", lambda environ=None: True)
    monkeypatch.setattr(ie, "drop_privileges", lambda uid=None: dropped.append(uid))
    assert ie.drop_to_call_user(4242, {}) == ie._CALL_UID_BASE + 4242 and dropped == [ie._CALL_UID_BASE + 4242]


def test_root_that_cannot_drop_refuses_to_run(monkeypatch):
    _as_root(monkeypatch)
    monkeypatch.setattr(ie, "can_drop_privileges", lambda environ=None: False)
    with pytest.raises(ie.IsolatedExecutionError, match="cannot become an unprivileged user"):
        ie.drop_to_call_user(1, {})
    monkeypatch.setattr(ie, "can_drop_privileges", lambda environ=None: True)

    def refuse(uid=None):
        raise PermissionError("no")

    monkeypatch.setattr(ie, "drop_privileges", refuse)
    with pytest.raises(ie.IsolatedExecutionError, match="could not drop root privileges"):
        ie.drop_to_call_user(1, {})


@pytest.mark.parametrize("seen, server_uid, state", [
    ({"uid": 0, "euid": 0, "gid": 0}, 0, "root"),
    ({"uid": 100005, "euid": 100005, "gid": 0}, 0, "per_call_user"),
    ({"uid": 1000, "euid": 1000, "gid": 1000}, 1000, "unprivileged"),
])
def test_identity_status_names_what_the_child_proved(monkeypatch, seen, server_uid, state):
    monkeypatch.setattr(ie, "run_isolated", lambda *a, **k: seen)
    monkeypatch.setattr(os, "getuid", lambda: server_uid)
    out = ie.child_identity_status({})
    assert out["state"] == state and out["verified"] is (state != "root")
    monkeypatch.setattr(ie, "run_isolated", lambda *a, **k: pytest.fail("cached"))
    assert ie.child_identity_status({}) is out


def test_identity_status_reports_a_child_that_could_not_start(monkeypatch):
    def boom(*a, **k):
        raise ie.IsolatedExecutionError("no")

    monkeypatch.setattr(ie, "run_isolated", boom)
    out = ie.child_identity_status({}, force=True)
    assert out["state"] == "failed" and out["verified"] is False and out["detail"] == "IsolatedExecutionError"


def test_task_count_inside_a_user_namespace_counts_only_its_own_tasks(monkeypatch):
    monkeypatch.setattr(ie, "_IN_USER_NAMESPACE", True)
    assert ie._uid_task_count() == len(os.listdir("/proc/self/task")) + 1
    monkeypatch.setattr(ie, "_IN_USER_NAMESPACE", False)
    assert ie._uid_task_count() >= 1


def test_signal_isolation_picks_the_strongest_available_boundary(monkeypatch):
    monkeypatch.setattr(ie, "_enter_pid_namespace", lambda: True)
    assert ie.isolate_signals({}) == "namespace"
    monkeypatch.setattr(ie, "_enter_pid_namespace", lambda: False)
    monkeypatch.setattr(ie, "_install_seccomp", lambda program: True)
    monkeypatch.setattr(ie, "_signal_filter_program", lambda *a: b"")
    assert ie.isolate_signals({}) == "seccomp"
    assert ie.isolate_signals({"NOTEBOOK_API_ISOLATE_SIGNAL_ISOLATION": "filter"}) == "seccomp"
    assert ie.isolate_signals({"NOTEBOOK_API_ISOLATE_SIGNAL_ISOLATION": "0"}) == "none"


def test_required_signal_isolation_fails_closed(monkeypatch):
    monkeypatch.setattr(ie, "_enter_pid_namespace", lambda: False)
    monkeypatch.setattr(ie, "_install_seccomp", lambda program: False)
    monkeypatch.setattr(ie, "_signal_filter_program", lambda *a: b"")
    with pytest.raises(ie.IsolatedExecutionError, match="neither a PID namespace nor a seccomp"):
        ie.isolate_signals({"NOTEBOOK_API_ISOLATE_REQUIRE_SIGNAL_ISOLATION": "1"})
    with pytest.raises(ie.IsolatedExecutionError, match="conflicts"):
        ie.isolate_signals({"NOTEBOOK_API_ISOLATE_SIGNAL_ISOLATION": "0", "NOTEBOOK_API_ISOLATE_REQUIRE_SIGNAL_ISOLATION": "1"})


@pytest.mark.parametrize("probe, state, siblings", [
    ({"mode": "namespace", "server_reachable": False}, "verified", True),
    ({"mode": "seccomp", "server_reachable": False}, "verified", False),
    ({"mode": "seccomp", "server_reachable": True}, "failed", False),
    ({"mode": "none", "server_reachable": False}, "failed", False),
])
def test_signal_status_is_what_a_child_proved(monkeypatch, probe, state, siblings):
    monkeypatch.setattr(ie, "run_isolated", lambda *a, **k: probe)
    out = ie.signal_isolation_status({}, force=True)
    assert out["state"] == state and out["protects_sibling_calls"] is siblings


def test_signal_status_reports_disabled_and_failed(monkeypatch):
    assert ie.signal_isolation_status({"NOTEBOOK_API_ISOLATE_SIGNAL_ISOLATION": "0"})["state"] == "disabled"

    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(ie, "run_isolated", boom)
    assert ie.signal_isolation_status({}, force=True)["state"] == "failed"


def test_the_user_namespace_probe_is_cached(monkeypatch):
    monkeypatch.setattr(ie, "_USERNS_USABLE", True)
    assert ie._userns_usable() is True
    monkeypatch.setattr(ie, "_USERNS_USABLE", False)
    assert ie._userns_usable() is False


class _FakeLibc:
    def __init__(self, unshare_results):
        self.results = list(unshare_results)
        self.calls = []

    def unshare(self, flags):
        self.calls.append(("unshare", flags))
        return self.results.pop(0)

    def prctl(self, *args):
        self.calls.append(("prctl", args[:2]))
        return 1


def _fake_kernel(monkeypatch, unshare_results, fork_result=0):
    import ctypes

    libc = _FakeLibc(unshare_results)
    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: libc)
    monkeypatch.setattr(os, "fork", lambda: fork_result)
    monkeypatch.setattr(ie, "_write_proc", lambda path, text: None)
    monkeypatch.setattr(ie, "_drop_all_capabilities", lambda: None)
    monkeypatch.setattr(ie, "_IN_USER_NAMESPACE", False)
    return libc


def test_a_plain_pid_namespace_is_entered_as_its_init(monkeypatch):
    libc = _fake_kernel(monkeypatch, [0])
    assert ie._enter_pid_namespace() is True
    assert ("unshare", ie._CLONE_NEWPID) in libc.calls and ("prctl", (1, 9)) in libc.calls


def test_a_user_namespace_is_set_up_only_when_the_probe_says_it_works(monkeypatch):
    libc = _fake_kernel(monkeypatch, [-1])
    monkeypatch.setattr(ie, "_USERNS_USABLE", False)
    assert ie._enter_pid_namespace() is False and len(libc.calls) == 1
    libc = _fake_kernel(monkeypatch, [-1, 0])
    monkeypatch.setattr(ie, "_USERNS_USABLE", True)
    assert ie._enter_pid_namespace() is True and ie._IN_USER_NAMESPACE is True
    assert ("unshare", ie._CLONE_NEWUSER | ie._CLONE_NEWPID) in libc.calls


def test_a_user_namespace_that_cannot_be_mapped_is_an_error_not_a_half_state(monkeypatch):
    _fake_kernel(monkeypatch, [-1, 0])
    monkeypatch.setattr(ie, "_USERNS_USABLE", True)

    def denied(path, text):
        raise PermissionError("setgroups")

    monkeypatch.setattr(ie, "_write_proc", denied)
    with pytest.raises(ie.IsolatedExecutionError, match="user namespace could not be set up"):
        ie._enter_pid_namespace()


def test_the_intermediate_process_waits_and_passes_the_status_on(monkeypatch):
    _fake_kernel(monkeypatch, [0], fork_result=4321)
    monkeypatch.setattr(os, "waitpid", lambda pid, flags: (pid, 3 << 8))
    exits = []

    def leave(code):
        exits.append(code)
        raise SystemExit(code)

    monkeypatch.setattr(os, "_exit", leave)
    with pytest.raises(SystemExit):
        ie._enter_pid_namespace()
    assert exits == [3]


def test_the_probe_runs_once_in_a_throwaway_process(monkeypatch):
    monkeypatch.setattr(ie, "_USERNS_USABLE", None)
    first = ie._userns_usable()
    assert isinstance(first, bool) and ie._userns_usable() is first
