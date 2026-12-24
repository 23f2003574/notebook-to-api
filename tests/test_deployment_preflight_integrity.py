"""preflight on a compile-project folder checks every service and the root docker-compose.yml that starts them."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from backend.deployment_preflight import _host_port, preflight
from tests.live_service import write_notebook

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    base = tmp_path_factory.mktemp("proj")
    write_notebook(base / "p" / "one.ipynb", "def f(x: int) -> int:\n    return x\n")
    write_notebook(base / "p" / "two.ipynb", "def g(x: int) -> int:\n    return x\n")
    env = {**os.environ, "PYTHONPATH": str(ROOT), "NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES": "0"}
    result = subprocess.run([sys.executable, "-m", "backend.cli", "compile-project", "p", "--output", "proj"], cwd=base, env=env,
                            capture_output=True, text=True, timeout=600)
    assert result.returncode == 0, result.stdout + result.stderr
    return base / "proj"


def _copy(project, tmp_path):
    shutil.copytree(project, tmp_path / "proj")
    return tmp_path / "proj"


def _codes(findings, severity="error"):
    return {f["code"] for f in findings if f["severity"] == severity}


def test_a_fresh_project_passes_and_reports_per_service(project):
    findings = preflight(str(project))
    assert not _codes(findings)
    assert all(f["file"].split("/")[0] in ("one", "two", "docker-compose.yml", "project.json") for f in findings)


def test_the_cli_checks_the_project_root(project):
    result = subprocess.run([sys.executable, "-m", "backend.cli", "preflight", "--app-dir", str(project), "--json"],
                            env={**os.environ, "PYTHONPATH": str(ROOT)}, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0 and json.loads(result.stdout)["status"] == "passed"


def test_a_broken_service_fails_the_project(project, tmp_path):
    root = _copy(project, tmp_path)
    (root / "two" / "Dockerfile").unlink()
    found = preflight(str(root))
    assert {"missing-file", "missing-build-context"} <= _codes(found)
    assert any(f["file"] == "two/Dockerfile" and "service two" in f["message"] for f in found)


def test_conflicting_host_ports_and_unbuilt_services_are_errors(project, tmp_path):
    root = _copy(project, tmp_path)
    text = (root / "docker-compose.yml").read_text().replace("${TWO_PORT:-8002}", "${TWO_PORT:-8001}")
    (root / "docker-compose.yml").write_text(text.replace("build: ./two", "build: ./elsewhere"))
    assert {"host-port-conflict", "service-not-in-compose", "missing-build-context"} <= _codes(preflight(str(root)))


def test_root_compose_hardening_is_checked(project, tmp_path):
    root = _copy(project, tmp_path)
    text = (root / "docker-compose.yml").read_text()
    (root / "docker-compose.yml").write_text(text.replace("    restart: unless-stopped\n", "    restart: unless-stopped\n    privileged: true\n", 1))
    assert "privileged-container" in _codes(preflight(str(root)))


def test_host_port_parsing():
    assert _host_port("${NOTEBOOK_API_BIND_ADDRESS:-127.0.0.1}:${ONE_PORT:-8001}:8000") == "8001"
    assert _host_port("9000:8000") == "9000" and _host_port("8000") is None and _host_port({"published": "${X:-7}"}) == "7"
