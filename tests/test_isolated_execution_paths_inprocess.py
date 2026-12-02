"""Isolation decisions that need a kernel feature, tested in this process with the kernel calls faked, so they are
measured whatever the host supports (nothing here enforces anything on the test process)."""
import ctypes
import sys
import types

import pytest

from backend.runtime import isolated_execution as iso

REQUIRED = {"NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN": "1"}


def test_reserving_a_store_that_cannot_be_created_warns_or_refuses_when_required(tmp_path, monkeypatch, caplog):
    env = {"NOTEBOOK_API_ISOLATE_HIDE_STORAGE": "1", "NOTEBOOK_API_DASHBOARD_KEYS_DB": str(tmp_path / "d" / "keys.db")}
    monkeypatch.setattr(iso.os, "makedirs", lambda *a, **k: (_ for _ in ()).throw(PermissionError(13, "Permission denied")))
    assert iso.reserve_service_paths(env) == [] and "reserve_failed" in caplog.text
    with pytest.raises(iso.IsolatedExecutionError, match="cannot reserve"):
        iso.reserve_service_paths({**env, **REQUIRED})


def test_a_slot_directory_that_cannot_be_created_warns_or_refuses_when_required(tmp_path, monkeypatch, caplog):
    keys = tmp_path / "keys.db"
    keys.write_text("")
    env = {"NOTEBOOK_API_ISOLATE_HIDE_STORAGE": "1", "NOTEBOOK_API_DASHBOARD_KEYS_DB": str(keys),
           "NOTEBOOK_API_DASHBOARD_COMPILE_SLOT_DIR": str(tmp_path / "slots")}
    monkeypatch.setattr(iso.os, "makedirs", lambda *a, **k: (_ for _ in ()).throw(PermissionError(13, "Permission denied")))
    assert iso.reserve_service_paths(env) == [] and "reserve_failed" in caplog.text
    with pytest.raises(iso.IsolatedExecutionError, match="cannot reserve"):
        iso.reserve_service_paths({**env, **REQUIRED})


def test_a_store_created_by_another_worker_first_is_fine(tmp_path, monkeypatch):
    (tmp_path / "slots").mkdir()  # every protected path already exists, whatever the working directory holds
    env = {"NOTEBOOK_API_ISOLATE_HIDE_STORAGE": "1", "NOTEBOOK_API_DASHBOARD_KEYS_DB": str(tmp_path / "keys.db"),
           "NOTEBOOK_API_DASHBOARD_COMPILE_SLOT_DIR": str(tmp_path / "slots")}
    real_open = iso.os.open

    def racing(path, flags, mode=0o777):
        (tmp_path / "keys.db").write_text("")
        return real_open(path, flags, mode)

    monkeypatch.setattr(iso.os, "open", racing)
    assert iso.reserve_service_paths(env) == []


def test_hiding_on_a_platform_without_landlock_warns_or_refuses_when_required(tmp_path, monkeypatch, caplog):
    db = tmp_path / "audit.db"
    db.write_text("x")
    env = {"NOTEBOOK2API_GOVERNANCE_DATABASE_PATH": str(db)}
    monkeypatch.setattr(iso.sys, "platform", "darwin")
    assert iso.hide_protected_paths(env) == [] and "unsupported_platform" in caplog.text
    with pytest.raises(iso.IsolatedExecutionError, match="cannot hide paths"):
        iso.hide_protected_paths({**env, **REQUIRED})


class FakeLibc:
    def __init__(self, version=1, ruleset=5, add_rule=0, restrict=0, no_new_privs=0):
        self.version, self.ruleset, self.add_rule, self.restrict, self.nnp = version, ruleset, add_rule, restrict, no_new_privs

    def syscall(self, number, *args):
        if args[1:] == (0, 1):
            return self.version
        return {444: self.ruleset, 445: self.add_rule, 446: self.restrict}[number]

    def prctl(self, *args):
        return self.nnp


@pytest.fixture
def hide(tmp_path, monkeypatch):
    db = tmp_path / "audit.db"
    db.write_text("x")
    monkeypatch.setattr(iso.sys, "platform", "linux")
    monkeypatch.setattr(iso, "_landlock_rules", lambda protected: [(str(tmp_path), 0x7)])
    monkeypatch.setattr(iso.os, "close", lambda fd: None)
    return {"NOTEBOOK2API_GOVERNANCE_DATABASE_PATH": str(db)}


@pytest.mark.parametrize("libc, why", [
    (FakeLibc(version=0), "not available"), (FakeLibc(ruleset=-1), "could not be created"),
    (FakeLibc(add_rule=-1), "could not be installed"), (FakeLibc(restrict=-1), "could not be enforced"),
    (FakeLibc(no_new_privs=-1), "could not be enforced")])
def test_every_failed_landlock_step_warns_or_refuses_when_required(hide, monkeypatch, caplog, libc, why):
    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: libc)
    assert iso.hide_protected_paths(hide) == [] and "storage_not_hidden" in caplog.text
    with pytest.raises(iso.IsolatedExecutionError, match=why):
        iso.hide_protected_paths({**hide, **REQUIRED})


def test_a_path_that_stays_readable_after_enforcement_stops_a_required_run(hide, monkeypatch, caplog):
    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: FakeLibc())
    real_open, real_close = iso.os.open, iso.os.close
    monkeypatch.setattr(iso.os, "close", real_close)
    monkeypatch.setattr(iso.os, "open", lambda path, flags=0, *a, **k: real_open(path, flags, *a, **k) if flags != iso.os.O_PATH | iso.os.O_CLOEXEC | iso.os.O_NOFOLLOW else real_open(path, flags))
    assert iso.hide_protected_paths(hide) == [] and "still_readable" in caplog.text
    with pytest.raises(iso.IsolatedExecutionError, match="still readable"):
        iso.hide_protected_paths({**hide, **REQUIRED})


def test_secrets_held_by_loaded_modules_are_blanked(monkeypatch):
    module = types.ModuleType("fake_service_module")
    module.API_SECRET = "hunter2"
    module.TOKEN_LIST = ["hunter2", "x"]
    module.PASSWORD_MAP = {"k": "hunter2"}
    module.SECRET_BYTES = b"hunter2"
    module.SECRET_TUPLE = ("hunter2",)
    module.unrelated = "hunter2"
    module.PASSWORD_OTHER = "something else"
    monkeypatch.setitem(sys.modules, "fake_service_module", module)
    assert iso._blank_secrets_in_loaded_modules({"hunter2"}) == 5
    assert module.API_SECRET == "" and module.TOKEN_LIST == [] and module.SECRET_BYTES == b"" and module.SECRET_TUPLE == ()
    assert module.unrelated == "hunter2" and module.PASSWORD_OTHER == "something else"


def test_resource_limits_are_applied_without_exceeding_the_hard_limit(monkeypatch):
    import resource

    applied = []
    monkeypatch.setattr(resource, "getrlimit", lambda which: (0, 1024 * 1024 * 1024))
    monkeypatch.setattr(resource, "setrlimit", lambda which, value: applied.append((which, value)))
    iso._apply_memory_limit(4096)
    assert applied[-1] == (resource.RLIMIT_AS, (1024 * 1024 * 1024, 1024 * 1024 * 1024))
    monkeypatch.setattr(resource, "getrlimit", lambda which: (0, resource.RLIM_INFINITY))
    iso._apply_cpu_limit(2.5)
    assert applied[-1] == (resource.RLIMIT_CPU, (3, 4))


def test_network_status_treats_a_failing_libc_as_unavailable(monkeypatch):
    import platform

    monkeypatch.setattr(iso.sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: (_ for _ in ()).throw(OSError("no libc")))
    assert iso.network_status({})["state"] == "unavailable"


def test_a_process_whose_filter_is_already_installed_does_not_install_it_twice(monkeypatch):
    monkeypatch.setattr(iso, "_NETWORK_BLOCKED", True)
    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not touch libc")))
    assert iso.block_network() is True


def test_file_size_and_open_file_limits_follow_the_environment(monkeypatch):
    import resource
    import signal

    applied = []
    monkeypatch.setattr(resource, "getrlimit", lambda which: (0, 4096) if which == resource.RLIMIT_NOFILE else (0, resource.RLIM_INFINITY))
    monkeypatch.setattr(resource, "setrlimit", lambda which, value: applied.append((which, value)))
    monkeypatch.setattr(signal, "signal", lambda *a: None)
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_MAX_FILE_MB", "2")
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_MAX_OPEN_FILES", "999999")
    iso._apply_file_limits()
    assert (resource.RLIMIT_CORE, (0, 0)) in applied
    assert (resource.RLIMIT_FSIZE, (2 * 1024 * 1024, 2 * 1024 * 1024)) in applied  # hard limit lowered too
    assert (resource.RLIMIT_NOFILE, (4096, 4096)) in applied
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_MAX_FILE_MB", "not a number")
    applied.clear()
    iso._apply_file_limits()
    assert all(which != resource.RLIMIT_FSIZE for which, _ in applied)


def test_killing_a_process_group_ignores_a_missing_group_or_pid(monkeypatch):
    calls = []
    iso._kill_process_group(None)
    for error in (ProcessLookupError(), PermissionError()):
        monkeypatch.setattr(iso.os, "killpg", lambda pid, sig, error=error: (calls.append(pid), (_ for _ in ()).throw(error))[0])
        iso._kill_process_group(4242)
    assert calls == [4242, 4242]
