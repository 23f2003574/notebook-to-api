"""The container smoke test must not pass an image whose notebook cannot be imported, even though /health answers."""
import subprocess
import types

import httpx

from backend import cli
from backend.generator.docker_generator import smoke_test_readiness_failure

IMPORT_FAILED = {"status": "not_ready", "reason": "notebook_import_failed", "import_error": {
    "category": "missing_dependency", "error_type": "ModuleNotFoundError", "message": "No module named 'pandas'",
    "location": "notebook_module.py:1"}}


def _reply(status, body):
    return types.SimpleNamespace(status_code=status, json=lambda: body)


def test_an_import_failure_is_reported_with_its_error_and_location():
    detail = smoke_test_readiness_failure("h:1", lambda url: _reply(503, IMPORT_FAILED))
    assert "ModuleNotFoundError" in detail and "notebook_module.py:1" in detail and "/health" in detail


def test_a_ready_container_or_an_unreadable_ready_reply_is_not_a_failure():
    assert smoke_test_readiness_failure("h:1", lambda url: _reply(200, {"status": "ready"})) is None
    assert smoke_test_readiness_failure("h:1", lambda url: _reply(503, {"status": "not_ready", "reason": "draining"})) is None

    def broken(url):
        raise httpx.ConnectError("down")
    assert smoke_test_readiness_failure("h:1", broken) is None


def _fake_docker(monkeypatch, ready_status, ready_body):
    def run(cmd, **kwargs):
        out = {"run": "cid\n", "port": "127.0.0.1:5000\n", "inspect": "true 0\n"}.get(
            "run" if cmd[1] == "run" else cmd[1], "")
        return subprocess.CompletedProcess(cmd, 0, out, "")
    monkeypatch.setattr(cli.subprocess, "run", run)
    monkeypatch.setattr(cli, "smoke_test_run_command", lambda tag: ["docker", "run", tag])

    def get(url, timeout=None):
        return _reply(200, {}) if url.endswith("/health") else _reply(ready_status, ready_body)
    monkeypatch.setattr(httpx, "get", get)


def test_the_deploy_smoke_test_fails_when_the_notebook_cannot_be_imported(monkeypatch, tmp_path):
    _fake_docker(monkeypatch, 503, IMPORT_FAILED)
    result = cli._run_local_deploy_smoke_test("img", tmp_path)
    assert result["passed"] is False and result["status_code"] == 503 and "ModuleNotFoundError" in result["detail"]


def test_the_deploy_smoke_test_still_passes_a_ready_container(monkeypatch, tmp_path):
    _fake_docker(monkeypatch, 200, {"status": "ready"})
    assert cli._run_local_deploy_smoke_test("img", tmp_path)["passed"] is True
