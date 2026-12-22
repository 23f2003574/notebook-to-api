"""POST /api/compile reports an import-time failure instead of answering success."""
import json

import pytest
from fastapi.testclient import TestClient

from backend.dashboard import app

client = TestClient(app, raise_server_exceptions=False)
FN = "def f(x: int) -> int:\n    return x\n"


def _upload_and_compile(name, source, **extra):
    nb = {"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": source}]}
    client.post("/api/upload?overwrite=true", files={"file": (name, json.dumps(nb), "application/json")})
    return client.post("/api/compile", json={"notebook_path": name, **extra})


def test_a_notebook_that_cannot_be_imported_is_a_422_with_its_error_and_location(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_EXECUTION", "1")
    reply = _upload_and_compile("import_fails.ipynb", "x = 1 / 0\n" + FN)
    body = reply.json()
    assert reply.status_code == 422, body
    assert body["error"] == "notebook_import_failed" and body["stage"] == "import_validation"
    assert "ZeroDivisionError" in body["detail"] and "notebook_module.py" in body["detail"] and "1" in body["detail"]


def test_allow_import_errors_compiles_anyway(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_EXECUTION", "1")
    assert _upload_and_compile("import_fails2.ipynb", "x = 1 / 0\n" + FN, allow_import_errors=True).status_code == 200


def test_a_healthy_notebook_and_deployment_only_dependencies_still_compile(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_EXECUTION", "1")
    assert _upload_and_compile("healthy.ipynb", FN).json()["status"] == "success"
    assert _upload_and_compile("needs_env.ipynb", "import os\nT = os.environ['N2A_NOT_SET']\n" + FN).status_code == 200
    assert _upload_and_compile("needs_data.ipynb", "D = open('missing.csv').read()\n" + FN).status_code == 200


def test_a_rejected_compile_keeps_every_diagnostic_a_successful_one_reports(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_EXECUTION", "1")
    source = "from typing import Callable\ndef train_x(a: int):\n    return a\ndef bad(f: Callable):\n    return 1\nx = 1 / 0\n"
    rejected = _upload_and_compile("diag.ipynb", source)
    accepted = _upload_and_compile("diag.ipynb", source, allow_import_errors=True)
    assert (rejected.status_code, accepted.status_code) == (422, 200)
    rejected, accepted = rejected.json(), accepted.json()
    assert set(accepted) - {"message", "governance_audit"} <= set(rejected)
    for field in ("inferred_background", "skipped_functions", "startup_warnings", "endpoints", "functions"):
        assert rejected[field] == accepted[field], field
    assert rejected["inferred_background"] == ["train_x"] and "message" not in rejected
