"""preflight rejects a Compose file that would deploy an unsafe or non-shutting-down service."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from backend.compiler import compile_notebook
from backend.deployment_preflight import preflight
from tests.live_service import write_notebook

SOURCE = "def f(a: int) -> int:\n    return a\n"


@pytest.fixture
def app(tmp_path):
    compile_notebook(str(write_notebook(tmp_path / "nb.ipynb", SOURCE)), str(tmp_path / "app"))
    return tmp_path / "app"


def _codes(app):
    return {f["code"] for f in preflight(str(app))}


def _edit(app, old, new):
    path = app / "docker-compose.yml"
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new, 1))


def test_a_freshly_generated_bundle_has_no_deployment_errors(app):
    assert [f for f in preflight(str(app)) if f["severity"] == "error"] == []


def test_a_literal_api_key_is_rejected_without_printing_it(app):
    _edit(app, "NOTEBOOK_API_KEY=${NOTEBOOK_API_KEY:?", "NOTEBOOK_API_KEY=hunter2-secret-value #${NOTEBOOK_API_KEY:?")
    findings = [f for f in preflight(str(app)) if f["code"] == "hardcoded-secret"]
    assert findings and "hunter2" not in json.dumps(findings)


def test_wildcard_origin_privileged_and_docker_socket_are_errors(app):
    import yaml

    path = app / "docker-compose.yml"
    compose = yaml.safe_load(path.read_text())
    service = next(iter(compose["services"].values()))
    service["privileged"] = True
    service["volumes"] = ["/var/run/docker.sock:/var/run/docker.sock"]
    service["environment"] = [item for item in service["environment"] if not item.startswith("NOTEBOOK_API_ALLOWED_ORIGINS")] + [
        "NOTEBOOK_API_ALLOWED_ORIGINS=*"]
    path.write_text(yaml.safe_dump(compose))
    assert {"privileged-container", "docker-socket-mounted", "wildcard-origin"} <= _codes(app)


def test_a_stop_grace_period_shorter_than_the_app_shutdown_grace_is_an_error(app):
    _edit(app, "stop_grace_period: 45s", "stop_grace_period: 10s")
    assert "shutdown-grace-too-short" in _codes(app)


def test_missing_stop_grace_period_warns(app):
    _edit(app, "    stop_grace_period: 45s\n", "")
    assert "no-stop-grace-period" in _codes(app)


def test_local_packages_excluded_from_the_build_context_is_an_error(app):
    (app / "local_packages" / "x").mkdir(parents=True)
    (app / ".dockerignore").write_text((app / ".dockerignore").read_text() + "\nlocal_packages/\n")
    assert "local-packages-not-in-build-context" in _codes(app)
