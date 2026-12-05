"""An image is never built or pushed from dependencies that are not hash-locked unless someone said so, and the
decision is recorded."""
import json

import pytest
from fastapi import HTTPException

from backend import compiler
from backend.compiler import UnlockedDeploymentError, enforce_deploy_lock
from backend.routes import upload

DIGEST = "a" * 64
DOCKERFILE = "FROM python:3.13-slim\nRUN pip install --no-cache-dir -r requirements.txt\n"


@pytest.fixture(autouse=True)
def _gate_on(monkeypatch):
    monkeypatch.delenv("NOTEBOOK_API_ALLOW_UNLOCKED_DEPLOY", raising=False)
    monkeypatch.delenv("NOTEBOOK_API_HASH_LOCK", raising=False)


def _app(tmp_path, requirements, dockerfile=DOCKERFILE):
    (tmp_path / "requirements.txt").write_text(requirements)
    (tmp_path / "Dockerfile").write_text(dockerfile)
    return str(tmp_path)


def _locked(name="numpy", version="2.0.0", digest=DIGEST):
    return f"{name}=={version} \\\n    --hash=sha256:{digest}\n"


LOCKED_DOCKERFILE = DOCKERFILE.replace("pip install", "pip install --require-hashes")


def test_a_complete_lock_passes(tmp_path):
    out = enforce_deploy_lock(_app(tmp_path, _locked(), LOCKED_DOCKERFILE))
    assert out["status"] == "hash_locked" and out["reproducible"] is True and out["allow_unlocked"] is False


def test_no_dependencies_pass(tmp_path):
    assert enforce_deploy_lock(_app(tmp_path, "# nothing\n"))["status"] == "no_dependencies"


@pytest.mark.parametrize("requirements,dockerfile,state", [
    ("numpy\npandas\n", DOCKERFILE, "unpinned"),
    ("numpy==2.0.0\n", DOCKERFILE, "version_pinned"),
    (_locked(), DOCKERFILE, "hashes_not_enforced"),
    ("numpy==2.0.0 --hash=sha256:\n", LOCKED_DOCKERFILE, "unpinned"),            # an empty hash is not a hash
    ("numpy==2.0.0 --hash=sha256:abc123\n", LOCKED_DOCKERFILE, "unpinned"),      # nor is a truncated one
    (_locked() + "pandas==2.2.0\n", LOCKED_DOCKERFILE, "version_pinned"),        # one unhashed line spoils the lock
])
def test_anything_short_of_a_complete_lock_is_refused(tmp_path, requirements, dockerfile, state):
    with pytest.raises(UnlockedDeploymentError, match=state) as err:
        enforce_deploy_lock(_app(tmp_path, requirements, dockerfile))
    assert "Nothing was built" in str(err.value) and "--allow-unlocked" in str(err.value)


def test_resolver_failure_prevents_the_deployment(tmp_path, monkeypatch):
    def failing(direct, target=None):
        raise compiler.VersionResolutionError("no network")

    monkeypatch.setattr(compiler, "pip_hash_resolver", failing)
    directory = _app(tmp_path, "numpy==2.0.0\n")
    with pytest.raises(UnlockedDeploymentError, match="no network"):
        enforce_deploy_lock(directory, lock=True)
    assert (tmp_path / "requirements.txt").read_text() == "numpy==2.0.0\n"  # all or nothing


def test_a_resolver_that_returns_a_lock_makes_the_deploy_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(compiler, "pip_hash_resolver", lambda direct, target=None: [("numpy", "2.0.0", DIGEST)])
    monkeypatch.setattr(compiler, "write_sbom", lambda *_: None, raising=False)
    monkeypatch.setattr("backend.generator.sbom_generator.write_sbom", lambda *_: None)
    out = enforce_deploy_lock(_app(tmp_path, "numpy==2.0.0\n"), lock=True)
    assert out["status"] == "hash_locked"
    assert f"--hash=sha256:{DIGEST}" in (tmp_path / "requirements.txt").read_text()
    assert "--require-hashes" in (tmp_path / "Dockerfile").read_text()


def test_the_opt_out_is_explicit_and_recorded(tmp_path, monkeypatch):
    directory = _app(tmp_path, "numpy\n")
    out = enforce_deploy_lock(directory, allow_unlocked=True)
    assert out["status"] == "unlocked_allowed" and out["allow_unlocked"] is True and out["reproducible"] is False and out["reason"]
    monkeypatch.setenv("NOTEBOOK_API_ALLOW_UNLOCKED_DEPLOY", "1")
    assert enforce_deploy_lock(directory)["status"] == "unlocked_allowed"
    with pytest.raises(UnlockedDeploymentError):  # an explicit False beats the environment
        enforce_deploy_lock(directory, allow_unlocked=False)


@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    out = tmp_path / "generated"
    out.mkdir()
    monkeypatch.setattr(upload, "GENERATED_DIR", str(out))
    monkeypatch.setattr(upload, "UPLOAD_DIR", str(tmp_path))
    return out


def test_dashboard_deploy_refuses_before_building(dashboard, monkeypatch):
    _app(dashboard, "numpy\n")
    calls = []
    monkeypatch.setattr(upload, "_run_docker_command", lambda *a, **k: calls.append(a))
    with pytest.raises(HTTPException) as err:
        upload._deploy_generated_app({"force": True})
    assert err.value.status_code == 422 and "hash-locked" in err.value.detail and calls == []


def test_dashboard_dry_run_reports_the_lock_and_the_opt_out(dashboard):
    _app(dashboard, "numpy\n")
    with pytest.raises(HTTPException):
        upload._deploy_generated_app({"force": True, "dry_run": True})
    out = upload._deploy_generated_app({"force": True, "dry_run": True, "allow_unlocked": True})
    assert out["dependency_lock"]["status"] == "unlocked_allowed"
    _app(dashboard, _locked(), LOCKED_DOCKERFILE)
    assert upload._deploy_generated_app({"force": True, "dry_run": True})["dependency_lock"]["status"] == "hash_locked"


def test_dashboard_records_the_lock_status_in_history(dashboard, monkeypatch):
    _app(dashboard, "numpy\n")

    class Done:
        returncode, stdout, stderr = 0, "", ""

    monkeypatch.setattr(upload, "_run_docker_command", lambda *a, **k: Done())
    monkeypatch.setattr(upload, "_docker_inspect", lambda *a, **k: "sha256:abc")
    out = upload._deploy_generated_app({"force": True, "allow_unlocked": True})
    assert out["dependency_lock"]["allow_unlocked"] is True
    entry = upload._read_deploy_history()[-1]
    assert entry["dependency_lock"] == {"status": "unlocked_allowed", "state": "unpinned", "allow_unlocked": True}


def test_non_boolean_allowance_is_rejected(dashboard):
    _app(dashboard, "numpy\n")
    with pytest.raises(HTTPException) as err:
        upload._deploy_generated_app({"force": True, "allow_unlocked": "yes"})
    assert err.value.status_code == 400


def test_cli_deploy_refuses_and_names_the_escape_hatch(tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    nb = tmp_path / "n.ipynb"
    nb.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": "import numpy as np\n\ndef add(a: int, b: int) -> int:\n    return int(np.add(a, b))\n"}]}))
    env = {k: v for k, v in __import__("os").environ.items() if k != "NOTEBOOK_API_ALLOW_UNLOCKED_DEPLOY"}
    # An unreachable index makes the lock fail whether or not this machine has network access.
    env.update({"NOTEBOOK_API_RESOLVE_VERSIONS": "0", "NOTEBOOK_API_HASH_LOCK": "1", "PIP_INDEX_URL": "http://127.0.0.1:9/simple",
                "PIP_RETRIES": "0", "PIP_TIMEOUT": "2", "HTTPS_PROXY": "", "HTTP_PROXY": "", "https_proxy": "", "http_proxy": ""})
    root = Path(__file__).resolve().parents[1]
    done = subprocess.run([sys.executable, "-m", "backend.cli", "deploy", str(nb), "--output", str(tmp_path / "out"), "--dry-run"],
                          cwd=root, env=env, capture_output=True, text=True, timeout=300)
    assert done.returncode == 1 and "--allow-unlocked" in (done.stderr + done.stdout)
    allowed = subprocess.run([sys.executable, "-m", "backend.cli", "deploy", str(nb), "--output", str(tmp_path / "out2"), "--dry-run",
                              "--allow-unlocked", "--json"], cwd=root, env=env, capture_output=True, text=True, timeout=300)
    assert allowed.returncode == 0 and json.loads(allowed.stdout)["dependency_lock"]["status"] == "unlocked_allowed"
