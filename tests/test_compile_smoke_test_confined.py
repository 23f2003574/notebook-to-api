"""The dashboard's compile smoke test imports uploaded notebook code: it gets the confinement isolated calls get."""
import os
import sys

import pytest

from backend.routes import upload as upload_module
from backend.runtime.isolated_execution import network_status

HEALTHY = (
    "from fastapi import FastAPI\n"
    "app = FastAPI()\n"
    "@app.get('/health')\n"
    "def health():\n    return {'ok': True}\n"
)
needs_seccomp = pytest.mark.skipif(not (sys.platform.startswith("linux") and network_status()["seccomp_available"]),
                                   reason="needs seccomp")


@pytest.fixture
def smoke(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    counter = iter(range(1000))

    def run(top_level):
        name = f"confined_pkg_{next(counter)}"
        (tmp_path / name).mkdir()
        (tmp_path / name / "__init__.py").write_text("")
        (tmp_path / name / "app.py").write_text(top_level + HEALTHY)
        return upload_module._run_compile_smoke_test(name)

    return run


def _probe(body):
    """Top-level code that fails the import (and so the smoke test) with the observed fact when `body` is true."""
    return f"import os, socket\nif {body}:\n    raise RuntimeError('ESCAPED')\n"


@needs_seccomp
def test_import_time_code_cannot_open_a_socket(smoke):
    code = "import socket\ntry:\n    socket.socket(socket.AF_INET, socket.SOCK_STREAM).close()\n    raise RuntimeError('ESCAPED')\nexcept PermissionError:\n    pass\n"
    result = smoke(code)
    assert result["passed"] is True, result


@needs_seccomp
def test_the_network_opt_out_is_explicit(smoke, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_SMOKE_TEST_ALLOW_NETWORK", "1")
    result = smoke("import socket\nsocket.socket(socket.AF_INET, socket.SOCK_STREAM).close()\n")
    assert result["passed"] is True, result


def test_credentials_of_any_name_are_not_visible(smoke, monkeypatch):
    for name in ("OPENAI_API_KEY", "SOME_SECRET_TOKEN", "NOTEBOOK_API_DASHBOARD_KEY"):
        monkeypatch.setenv(name, "hostvalue")
    result = smoke("import os\nleaks = [k for k in ('OPENAI_API_KEY', 'SOME_SECRET_TOKEN', 'NOTEBOOK_API_DASHBOARD_KEY') if k in os.environ]\n"
                   "assert not leaks, leaks\n")
    assert result["passed"] is True, result


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Landlock is Linux only")
def test_service_databases_are_hidden_from_the_notebook(smoke, tmp_path, monkeypatch):
    from backend.runtime.isolated_execution import landlock_available

    if not landlock_available():
        pytest.skip("this kernel has no Landlock")
    db = tmp_path / "audit.db"
    db.write_text("secret audit rows")
    monkeypatch.setenv("NOTEBOOK2API_GOVERNANCE_DATABASE_PATH", str(db))
    result = smoke(f"try:\n    open({str(db)!r}).read()\n    raise RuntimeError('ESCAPED')\nexcept PermissionError:\n    pass\n")
    assert result["passed"] is True, result


@pytest.mark.skipif(not hasattr(os, "fork"), reason="POSIX only")
def test_oversized_writes_fail(smoke, tmp_path):
    big = tmp_path / "big.bin"
    result = smoke("import signal\nsignal.signal(signal.SIGXFSZ, signal.SIG_IGN)\n"
                   f"try:\n    open({str(big)!r}, 'wb').write(b'x' * (600 * 1024 * 1024))\n    raise RuntimeError('ESCAPED')\nexcept OSError:\n    pass\n")
    assert result["passed"] is True, result


def test_a_confinement_that_cannot_be_installed_refuses_to_run_the_notebook(smoke, monkeypatch):
    monkeypatch.setattr(upload_module, "_SMOKE_TEST_CHILD_SCRIPT", upload_module._SMOKE_TEST_CHILD_SCRIPT.replace(
        "ie.block_network()", "raise OSError('seccomp refused')"))
    result = smoke("open('RAN', 'w').close()\n")
    assert result["passed"] is False and "was not run" in result["detail"]
    assert not os.path.exists("RAN")


def test_a_healthy_app_still_passes(smoke):
    assert smoke("x = 1\n")["passed"] is True
