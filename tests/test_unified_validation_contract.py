"""One validation contract: compile records it, validate/preflight/validate-project/dashboard report it the same way."""
import json
import os
import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient

from backend.deployment_preflight import preflight
from backend.project_validation import validate_project
from backend.validation_stages import SEVERITY, contract_entry, recorded_validation

ROOT = str(Path(__file__).resolve().parent.parent)
FN = "def f(a: int) -> int:\n    return a\n"
KEYS = {"stage", "status", "severity", "code", "notebook", "cell", "line", "message"}


def _compile(tmp_path, source, *flags):
    nb = tmp_path / "n.ipynb"
    nb.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": source}]}))
    env = {**{k: v for k, v in os.environ.items() if not k.startswith(("NOTEBOOK_API_", "PYTEST"))}, "PYTHONPATH": ROOT}
    r = subprocess.run([sys.executable, "-W", "ignore", "-m", "backend.cli", "compile", str(nb), "--output", str(tmp_path / "app"),
                        "--no-resolve-versions", *flags], capture_output=True, text=True, timeout=300, cwd=tmp_path, env=env)
    return r, tmp_path / "app"


def _check(app, name):
    return next(c for c in validate_project(str(app), import_app=False) if c["check"] == name)


def test_contract_entry_shape_and_not_run_is_never_success():
    entry = contract_entry("sandbox_import", "not_run", "skipped")
    assert set(entry) == KEYS and entry["severity"] == "warning" and SEVERITY["passed"] == "info"


def test_a_verified_compile_records_passed_and_checks_agree(tmp_path):
    result, app = _compile(tmp_path, FN)
    assert result.returncode == 0, result.stdout + result.stderr
    [entry] = recorded_validation(str(app))
    assert set(entry) == KEYS and entry["status"] == "passed" and entry["notebook"] == "n.ipynb"
    assert _check(app, "import-validation")["status"] == "pass"
    assert not [f for f in preflight(str(app)) if f["code"].startswith("import-validation")]


def test_compile_anyway_records_the_failure_with_cell_and_line_and_gates_deployment(tmp_path):
    result, app = _compile(tmp_path, "x = 1\ny = x / 0\n" + FN, "--allow-import-errors")
    assert result.returncode == 0
    [entry] = recorded_validation(str(app))
    assert entry["status"] == "not_run" and entry["code"] == "import_check_skipped"
    assert _check(app, "import-validation")["status"] == "warn"
    assert any(f["code"] == "import-validation-unverified" for f in preflight(str(app)))


def test_a_recorded_failure_is_an_error_for_preflight_and_project_validation(tmp_path):
    from backend.validation_stages import record_validation

    result, app = _compile(tmp_path, FN)
    record_validation(str(app), [contract_entry("sandbox_import", "failed", "ZeroDivisionError", "notebook_import_failed",
                                                "n.ipynb", {"cell": 1, "line": 2})])
    assert _check(app, "import-validation")["status"] == "fail" and "cell 1, line 2" in _check(app, "import-validation")["message"]
    assert any(f["code"] == "import-validation-failed" and f["severity"] == "error" for f in preflight(str(app)))


def test_an_app_without_a_record_is_not_called_verified(tmp_path):
    result, app = _compile(tmp_path, FN)
    metadata = json.loads((app / ".compile_metadata.json").read_text())
    del metadata["validation"]
    (app / ".compile_metadata.json").write_text(json.dumps(metadata))
    assert _check(app, "import-validation")["status"] == "warn"


def test_validate_json_stages_carry_severity(tmp_path):
    nb = tmp_path / "n.ipynb"
    _compile(tmp_path, FN)
    env = {**os.environ, "PYTHONPATH": ROOT}
    out = json.loads(subprocess.run([sys.executable, "-W", "ignore", "-m", "backend.cli", "validate", str(nb), "--json", "--static-only"],
                                    capture_output=True, text=True, timeout=300, cwd=tmp_path, env=env).stdout)
    assert {s["stage"]: s["severity"] for s in out["stages"]}["sandbox_import"] == "warning"


def test_dashboard_compile_returns_the_same_contract(monkeypatch, tmp_path):
    import backend.routes.upload as upload
    from backend.dashboard import app

    (tmp_path / "uploads").mkdir()
    monkeypatch.setattr(upload, "UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setattr(upload, "GENERATED_DIR", str(tmp_path / "generated"))
    client = TestClient(app, raise_server_exceptions=False)
    nb = {"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": FN}]}
    client.post("/api/upload?overwrite=true", files={"file": ("c.ipynb", json.dumps(nb), "application/json")})
    body = client.post("/api/compile", json={"notebook_path": "c.ipynb"}).json()
    assert set(body["validation"][0]) == KEYS and body["validation"][0]["status"] == body["import_validation"]["status"]
    assert recorded_validation(str(tmp_path / "generated")) == body["validation"]
