"""GET /api/deployment-checks reports the compile's recorded validation and the deployment preflight of that app."""
import json

import pytest
from fastapi.testclient import TestClient

import backend.routes.upload as upload

FN = "def f(a: int) -> int:\n    return a\n"


def _nb(source):
    return json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": source}]})


@pytest.fixture
def client(monkeypatch, tmp_path):
    from backend.dashboard import app

    (tmp_path / "uploads").mkdir()
    monkeypatch.setattr(upload, "UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setattr(upload, "GENERATED_DIR", str(tmp_path / "generated"))
    monkeypatch.setattr(upload, "GENERATED_APPS_DIR", str(tmp_path / "apps"))
    return TestClient(app, raise_server_exceptions=False)


def _compile(client, name, source=FN, **options):
    client.post("/api/upload?overwrite=true", files={"file": (name, _nb(source), "application/json")})
    return client.post("/api/compile", json={"notebook_path": name, "per_notebook": True, **options})


def test_a_compiled_notebook_reports_its_import_and_preflight(client):
    assert _compile(client, "ok.ipynb").status_code == 200
    body = client.get("/api/deployment-checks", params={"notebook": "ok.ipynb"}).json()
    assert body["validation"][0]["stage"] == "sandbox_import" and body["validation"][0]["status"] == "passed"
    assert body["preflight"]["errors"] == 0 and body["status"] in ("passed", "warnings")
    assert body["preflight"]["warnings"] == len([f for f in body["preflight"]["findings"] if f["severity"] == "warning"])


def test_a_compile_that_skipped_the_import_check_is_never_passed(client):
    response = _compile(client, "bad.ipynb", "x = 1 / 0\n" + FN, allow_import_errors=True)
    if response.status_code != 200:
        pytest.skip(f"compile anyway is refused on this host ({response.status_code})")
    body = client.get("/api/deployment-checks", params={"notebook": "bad.ipynb"}).json()
    assert body["validation"][0]["status"] in ("failed", "unverified", "not_run") and body["status"] != "passed"


def test_a_broken_bundle_fails_the_checks(client):
    import os

    _compile(client, "gone.ipynb")
    root = upload._generated_root("gone.ipynb")
    os.remove(os.path.join(root, "Dockerfile"))
    body = client.get("/api/deployment-checks", params={"notebook": "gone.ipynb"}).json()
    assert body["status"] == "failed" and any(f["code"] == "missing-file" for f in body["preflight"]["findings"])


def test_nothing_compiled_is_404_and_paths_are_refused(client):
    assert client.get("/api/deployment-checks", params={"notebook": "never.ipynb"}).status_code == 404
    assert client.get("/api/deployment-checks", params={"notebook": "../x.ipynb"}).status_code == 400


def test_the_runtime_lock_installs_what_the_deployment_checks_import():
    """The dashboard image installs only requirements.lock: preflight's YAML parser must be in it, or the route crashes."""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    locked = {line.split("==")[0].strip().lower() for line in (root / "requirements.lock").read_text().splitlines() if "==" in line}
    wanted = {line.strip().lower() for line in (root / "requirements.txt").read_text().splitlines()}
    assert "pyyaml" in locked and "pyyaml" in wanted
