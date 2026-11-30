"""The network-blocking decisions, tested in this process with the kernel calls faked (nothing is really filtered)."""
import types

import pytest

from backend.runtime import isolated_execution as iso


class FakeLibc:
    def __init__(self, no_new_privs=0, seccomp=0, get=0):
        self.results = {38: no_new_privs, 22: seccomp, 21: get}
        self.calls = []

    def prctl(self, option, *args):
        self.calls.append(option)
        return self.results.get(option, 0)


def _fake(monkeypatch, libc, *, refuses_sockets=True, machine="x86_64"):
    import ctypes
    import platform
    import socket

    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: libc)
    monkeypatch.setattr(platform, "machine", lambda: machine)
    monkeypatch.setattr(iso.sys, "platform", "linux")

    class Sock:
        def __init__(self, *a, **k):
            if refuses_sockets:
                raise PermissionError(1, "denied")

        def close(self):
            pass

    monkeypatch.setattr(socket, "socket", Sock)


def test_the_filter_is_installed_then_verified_against_a_real_socket_attempt(monkeypatch):
    libc = FakeLibc()
    _fake(monkeypatch, libc)
    assert iso.block_network({}) is True and libc.calls == [38, 22]


def test_an_installed_filter_that_still_lets_sockets_open_stops_the_run(monkeypatch):
    _fake(monkeypatch, FakeLibc(), refuses_sockets=False)
    with pytest.raises(iso.IsolatedExecutionError, match="still open"):
        iso.block_network({})


@pytest.mark.parametrize("libc, reason", [(FakeLibc(no_new_privs=-1), "no_new_privs"), (FakeLibc(seccomp=-1), "refused")])
def test_a_refused_step_warns_or_refuses_when_required(monkeypatch, caplog, libc, reason):
    _fake(monkeypatch, libc)
    assert iso.block_network({}) is False and "network_not_blocked" in caplog.text
    with pytest.raises(iso.IsolatedExecutionError, match=reason):
        iso.block_network({"NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK": "1"})


def test_an_unsupported_architecture_or_platform_is_reported(monkeypatch):
    _fake(monkeypatch, FakeLibc(), machine="riscv64")
    assert iso.block_network({}) is False
    with pytest.raises(iso.IsolatedExecutionError, match="unsupported"):
        iso.block_network({"NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK": "1"})
    assert iso.network_status({})["state"] == "unavailable"


def test_the_opt_out_is_logged_and_reported(caplog):
    assert iso.block_network({"NOTEBOOK_API_ISOLATE_ALLOW_NETWORK": "1"}) is False and "network_allowed" in caplog.text
    assert iso.network_status({"NOTEBOOK_API_ISOLATE_ALLOW_NETWORK": "1"})["state"] == "allowed"


def test_status_is_enforced_when_seccomp_answers_and_unavailable_when_it_does_not(monkeypatch):
    _fake(monkeypatch, FakeLibc(get=0))
    assert iso.network_status({"NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK": "1"}) == {
        "state": "enforced", "seccomp_available": True, "required": True}
    _fake(monkeypatch, FakeLibc(get=-1))
    assert iso.network_status({})["state"] == "unavailable"


def test_startup_refuses_when_network_blocking_is_required_but_unavailable(monkeypatch):
    _fake(monkeypatch, FakeLibc(get=-1))
    with pytest.raises(iso.IsolatedExecutionError, match="REQUIRE_NO_NETWORK"):
        iso.check_isolation_for_startup({"NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK": "1"})
    assert iso.check_isolation_for_startup({})["state"] in {"disabled", "enforced", "unavailable"}


def test_the_default_slot_directory_follows_the_governance_database():
    env = {"NOTEBOOK2API_GOVERNANCE_DATABASE_PATH": "/data/governance/notebook2api.db"}
    assert iso.default_compile_slot_dir(env) == "/data/governance/compile-slots"
    assert iso.default_compile_slot_dir({}).endswith("data/compile-slots")


def test_the_preview_child_installs_the_network_filter():
    from backend.exporters import openapi_exporter

    script = openapi_exporter._ISOLATED_SCRIPT
    assert script.index("module.hide_protected_paths()") < script.index("module.block_network()") < script.index("importlib.import_module(package")
    assert isinstance(types.SimpleNamespace(), object)


def test_the_openapi_preview_child_really_cannot_open_an_internet_socket(tmp_path, monkeypatch):
    """End to end through the real preview child: the notebook's import-time code meets the kernel's refusal."""
    import socket
    import sys

    from backend.exporters.openapi_exporter import isolated_openapi_schema

    if not sys.platform.startswith("linux") or not iso.network_status({})["seccomp_available"]:
        pytest.skip("needs seccomp")
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(4)
    package = tmp_path / "build" / "net_pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "app.py").write_text(
        "import socket\nfrom fastapi import FastAPI\n"
        "def attempt():\n    try:\n        socket.create_connection(('127.0.0.1', %d), timeout=2).close()\n"
        "        return 'OPEN'\n    except OSError as exc:\n        return type(exc).__name__\n"
        "app = FastAPI(title=attempt())\n" % server.getsockname()[1])
    try:
        assert isolated_openapi_schema(package, "net_pkg")["info"]["title"] == "PermissionError"
        monkeypatch.setenv("NOTEBOOK_API_ISOLATE_ALLOW_NETWORK", "1")
        assert isolated_openapi_schema(package, "net_pkg")["info"]["title"] == "OPEN"
    finally:
        server.close()
