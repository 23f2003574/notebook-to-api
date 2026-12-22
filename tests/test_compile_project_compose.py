"""The Compose file of a multi-notebook project starts working, hardened services, not a reduced copy of them."""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
KEY = "project-compose-test-key-0123456789"


def _nb(path, source):
    path.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": source}]}))


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    folder = tmp_path_factory.mktemp("compose_project")
    _nb(folder / "Sales Report.ipynb", "import os\nREGION = os.environ.get('SALES_REGION', 'eu')\ndef total(x: int) -> int:\n    return x + 1\n")
    _nb(folder / "2prices.ipynb", "def double(x: int) -> int:\n    return x * 2\n")
    proc = subprocess.run([sys.executable, "-m", "backend.cli", "compile-project", str(folder), "--output", "proj", "--no-resolve-versions"],
                          cwd=folder, capture_output=True, text=True, env={**os.environ, "PYTHONPATH": str(ROOT)}, timeout=300)
    assert proc.returncode == 0, proc.stderr
    return folder / "proj"


def _substitute(text, env):
    """Compose's ${NAME:-default} and ${NAME:?message}, innermost first."""
    pattern = re.compile(r"\$\{(\w+)(:-|:\?)([^${}]*)\}")

    def value(match):
        name, kind, rest = match.groups()
        if env.get(name):
            return env[name]
        if kind == ":?":
            raise ValueError(f"required variable {name} is missing a value: {rest}")
        return rest

    while pattern.search(text):
        text = pattern.sub(value, text)
    return text


def _load(project, env):
    return yaml.safe_load(_substitute((project / "docker-compose.yml").read_text(), env))


def test_project_services_keep_everything_the_single_notebook_compose_has(project):
    env = {"NOTEBOOK_API_KEY": KEY, "NOTEBOOK_API_ALLOWED_ORIGINS": "https://app.example.com"}
    loaded = _load(project, env)
    assert sorted(loaded["services"]) == ["2prices", "sales-report"]
    for name, service in loaded["services"].items():
        single = yaml.safe_load(_substitute((project / name / "docker-compose.yml").read_text(), env))["services"]
        single = next(iter(single.values()))
        assert set(service) == set(single)
        for same in ("restart", "security_opt", "cap_drop", "read_only", "tmpfs", "mem_limit", "cpus", "pids_limit", "logging",
                     "healthcheck", "stop_grace_period"):
            assert service[same] == single[same], same
        assert service["build"] == f"./{name}" and service["volumes"] == [f"{name}-task-data:/data"]
        differing = {a.split("=")[0] for a in set(service["environment"]) ^ set(single["environment"])}
        assert differing <= {"NOTEBOOK_API_PUBLIC_URL"}
    assert loaded["services"]["2prices"]["ports"] == ["127.0.0.1:8001:8000"]
    assert loaded["services"]["sales-report"]["ports"] == ["127.0.0.1:8002:8000"]
    assert set(loaded["volumes"]) == {"2prices-task-data", "sales-report-task-data"}
    assert "SALES_REGION" in loaded["services"]["sales-report"]["environment"]


def test_ports_can_be_changed_per_service(project):
    env = {"NOTEBOOK_API_KEY": KEY, "NOTEBOOK_API_ALLOWED_ORIGINS": "https://a.example", "SALES_REPORT_PORT": "9100", "SERVICE_2PRICES_PORT": "9200"}
    services = _load(project, env)["services"]
    assert services["sales-report"]["ports"] == ["127.0.0.1:9100:8000"] and services["2prices"]["ports"] == ["127.0.0.1:9200:8000"]
    assert "NOTEBOOK_API_PUBLIC_URL=http://localhost:9100" in services["sales-report"]["environment"]
    example = (project / ".env.example").read_text()
    assert "SALES_REPORT_PORT=8002" in example and "SERVICE_2PRICES_PORT=8001" in example


@pytest.mark.parametrize("missing", ["NOTEBOOK_API_KEY", "NOTEBOOK_API_ALLOWED_ORIGINS"])
@pytest.mark.parametrize("which", ["docker-compose.yml", "2prices/docker-compose.yml"])
def test_missing_required_settings_are_named(project, missing, which):
    env = {"NOTEBOOK_API_KEY": KEY, "NOTEBOOK_API_ALLOWED_ORIGINS": "https://a.example", missing: ""}
    with pytest.raises(ValueError, match=f"{missing} is missing a value: set {missing}"):
        _substitute((project / which).read_text(), env)


def _call(url, body=None):
    request = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"X-API-Key": KEY, "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.loads(response.read())


def _wait(url, seconds, failure):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            return _call(url)
        except (OSError, urllib.error.URLError):
            time.sleep(0.5)
    pytest.fail(failure())


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_each_service_starts_with_exactly_the_generated_environment(project, tmp_path):
    env = {"NOTEBOOK_API_KEY": KEY, "NOTEBOOK_API_ALLOWED_ORIGINS": "https://app.example.com"}
    calls = {"sales-report": ("/total", {"x": 4}, 5), "2prices": ("/double", {"x": 4}, 8)}
    for name, service in _load(project, env)["services"].items():
        app = tmp_path / name.replace("-", "_").replace("2", "two")
        shutil.copytree(project / name, app)
        container = dict(item.split("=", 1) for item in service["environment"] if "=" in item)
        container["NOTEBOOK_API_TASK_STORE_PATH"] = str(tmp_path / f"{app.name}.db")  # stands in for the /data volume
        port = _free_port()
        log = tmp_path / f"{app.name}.log"
        with log.open("w") as handle:
            server = subprocess.Popen([sys.executable, "-m", "uvicorn", f"{app.name}.app:app", "--port", str(port)], cwd=tmp_path,
                                      env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), **container}, stdout=handle, stderr=handle)
        try:
            _wait(f"http://127.0.0.1:{port}/health", 60, log.read_text)
            path, body, expected = calls[name]
            assert _call(f"http://127.0.0.1:{port}{path}", body)["result"] == expected
        except urllib.error.HTTPError as exc:
            pytest.fail(f"{exc.code} {exc.read()!r}\n{log.read_text()}")
        finally:
            server.terminate()
            server.wait(60)


def _docker_compose():
    return shutil.which("docker") and subprocess.run(["docker", "compose", "version"], capture_output=True).returncode == 0 \
        and subprocess.run(["docker", "info"], capture_output=True).returncode == 0


@pytest.mark.skipif(not _docker_compose(), reason="needs a running Docker daemon with compose")
def test_the_project_runs_in_docker(project):
    ports = {"sales-report": _free_port(), "2prices": _free_port()}
    compose = ["docker", "compose", "-p", "n2a-project-" + uuid.uuid4().hex[:8], "-f", str(project / "docker-compose.yml")]
    env = {**os.environ, "NOTEBOOK_API_KEY": KEY, "NOTEBOOK_API_ALLOWED_ORIGINS": "https://app.example.com",
           "SALES_REPORT_PORT": str(ports["sales-report"]), "SERVICE_2PRICES_PORT": str(ports["2prices"])}
    refused = subprocess.run(compose + ["config"], env={**env, "NOTEBOOK_API_ALLOWED_ORIGINS": ""}, capture_output=True, text=True)
    assert refused.returncode != 0 and "NOTEBOOK_API_ALLOWED_ORIGINS" in refused.stderr
    try:
        up = subprocess.run(compose + ["up", "-d", "--build"], env=env, capture_output=True, text=True, timeout=900)
        assert up.returncode == 0, up.stderr[-3000:]

        def logs():
            return subprocess.run(compose + ["logs"], env=env, capture_output=True, text=True).stdout[-4000:]

        for name, (path, expected) in {"sales-report": ("/total", 5), "2prices": ("/double", 8)}.items():
            _wait(f"http://127.0.0.1:{ports[name]}/health", 120, logs)
            assert _call(f"http://127.0.0.1:{ports[name]}{path}", {"x": 4})["result"] == expected, logs()
    finally:
        subprocess.run(compose + ["down", "-v", "--rmi", "local"], env=env, capture_output=True, timeout=180)
