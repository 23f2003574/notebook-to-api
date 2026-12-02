"""Isolated notebook children cannot open internet sockets: enforced by the kernel in a real forked child."""
import socket
import subprocess
import sys
import threading

import pytest

from backend.runtime import isolated_execution as iso

pytestmark = pytest.mark.skipif(not iso.network_status()["seccomp_available"] or not sys.platform.startswith("linux"),
                                reason="needs seccomp on x86_64 or aarch64 Linux")


@pytest.fixture
def listener():
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    threading.Thread(target=lambda: [server.accept() for _ in range(8)], daemon=True).start()
    yield server.getsockname()[1]
    server.close()


def _attempt(kind, port):
    def probe():
        try:
            if kind == "tcp4":
                socket.create_connection(("127.0.0.1", port), timeout=2).close()
            elif kind == "metadata":
                socket.create_connection(("169.254.169.254", 80), timeout=2).close()
            elif kind == "tcp6":
                socket.socket(socket.AF_INET6, socket.SOCK_STREAM).close()
            elif kind == "udp":
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM).close()
            elif kind == "dns":
                socket.getaddrinfo("example.com", 80)
            elif kind == "raw":
                socket.socket(socket.AF_PACKET, socket.SOCK_RAW).close()
            elif kind == "subprocess":
                code = f"import socket; socket.create_connection(('127.0.0.1', {port}), timeout=2)"
                return "OPEN" if subprocess.run([sys.executable, "-c", code]).returncode == 0 else "DENIED"
            return "OPEN"
        except OSError as exc:
            return "DENIED:" + type(exc).__name__
    return probe


@pytest.mark.parametrize("kind", ["tcp4", "metadata", "tcp6", "udp", "dns", "raw", "subprocess"])
def test_internet_sockets_are_denied_in_the_child(listener, kind):
    assert iso.run_isolated(_attempt(kind, listener), timeout=30).startswith("DENIED")


def test_the_parent_keeps_its_network(listener):
    iso.run_isolated(_attempt("tcp4", listener), timeout=30)
    socket.create_connection(("127.0.0.1", listener), timeout=2).close()


def test_socketpair_and_ordinary_computation_still_work():
    def work():
        a, b = socket.socketpair()
        a.sendall(b"ok")
        return b.recv(2).decode(), sum(range(10))

    assert iso.run_isolated(work, timeout=30) == ("ok", 45)


def test_a_child_cannot_create_any_unix_socket(tmp_path):
    def attempt(address):
        def probe():
            try:
                s = socket.socket(socket.AF_UNIX)
            except OSError as exc:
                return "DENIED:" + type(exc).__name__
            try:
                s.bind(address) if address == "bind" else s.connect(address)
            except OSError:
                pass
            return "OPEN"
        return probe

    assert iso.run_isolated(attempt(str(tmp_path / "s.sock")), timeout=30).startswith("DENIED")


def test_a_child_cannot_reach_an_abstract_unix_listener_in_its_parent():
    server = socket.socket(socket.AF_UNIX)
    server.bind("\0n2a-abstract-regression")
    server.listen(1)

    def probe():
        try:
            socket.socket(socket.AF_UNIX).connect("\0n2a-abstract-regression")
            return "CONNECTED"
        except OSError as exc:
            return "DENIED:" + type(exc).__name__

    try:
        assert iso.run_isolated(probe, timeout=30).startswith("DENIED")
    finally:
        server.close()


def test_multiprocessing_still_works_inside_the_child():
    import multiprocessing

    def work():
        parent, child = multiprocessing.Pipe()
        child.send(7)
        return parent.recv()

    assert iso.run_isolated(work, timeout=30) == 7


def test_socketpair_is_limited_to_unix_domain():
    def probe():
        try:
            socket.socketpair(socket.AF_INET)
            return "OPEN"
        except (OSError, ValueError) as exc:
            return "DENIED:" + type(exc).__name__

    assert iso.run_isolated(probe, timeout=30).startswith("DENIED")


def test_the_explicit_opt_out_lets_the_child_connect(listener, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_ALLOW_NETWORK", "1")
    assert iso.run_isolated(_attempt("tcp4", listener), timeout=30) == "OPEN"
    assert iso.network_status()["state"] == "allowed"


def test_required_mode_refuses_to_run_code_when_the_filter_cannot_be_installed(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK", "1")
    monkeypatch.setattr(iso, "_SECCOMP_ARCH", {})
    marker = tmp_path / "ran"

    def code():
        marker.write_text("x")

    with pytest.raises(iso.IsolatedExecutionError, match="cannot block network"):
        iso.run_isolated(code, timeout=30)
    assert not marker.exists()


def test_required_and_allowed_together_are_refused():
    with pytest.raises(iso.IsolatedExecutionError):
        iso.block_network({"NOTEBOOK_API_ISOLATE_ALLOW_NETWORK": "1", "NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK": "1"})


def test_an_unrequired_filter_failure_only_warns(monkeypatch, caplog):
    monkeypatch.setattr(iso, "_SECCOMP_ARCH", {})
    assert iso.block_network({}) is False and "network_not_blocked" in caplog.text


def test_the_program_is_well_formed_for_both_architectures():
    for arch in ("x86_64", "aarch64"):
        program = iso._seccomp_program(arch)
        assert len(program) % 8 == 0 and len(program) // 8 == 12


def test_generated_dashboard_deployments_require_network_isolation():
    from backend.generator.dashboard_deployment import generate_dashboard_deployment  # noqa: F401
    import backend.generator.dashboard_deployment as module

    assert "NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK" in open(module.__file__).read()
