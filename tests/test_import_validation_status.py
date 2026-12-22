"""An import check that could not judge the app is never reported as a verified success."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import backend.routes.upload as upload
from backend.compiler import import_validation
from backend.dashboard import app

client = TestClient(app, raise_server_exceptions=False)
FN = "def f(x: int) -> int:\n    return x\n"


@pytest.fixture
def private_storage(monkeypatch):
    """Uploads and output under an owner-only directory, as when root runs the dashboard from /root."""
    base = Path(tempfile.mkdtemp(prefix="n2a-private-"))
    assert base.stat().st_mode & 0o077 == 0
    (base / "uploads").mkdir()
    monkeypatch.setattr(upload, "UPLOAD_DIR", str(base / "uploads"))
    monkeypatch.setattr(upload, "GENERATED_DIR", str(base / "generated"))
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_EXECUTION", "1")
    yield base
    shutil.rmtree(base)


def _compile(source, **extra):
    nb = {"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": source}]}
    client.post("/api/upload?overwrite=true", files={"file": ("v.ipynb", json.dumps(nb), "application/json")})
    return client.post("/api/compile", json={"notebook_path": "v.ipynb", **extra})


def test_the_check_runs_for_an_owner_only_directory(private_storage):
    good = _compile(FN).json()
    assert good["status"] == "success" and good["import_validation"]["status"] == "passed"
    bad = _compile("x = 1 / 0\n" + FN)
    assert bad.status_code == 422 and bad.json()["error"] == "notebook_import_failed"
    assert bad.json()["import_validation"]["status"] == "failed"


def test_a_library_missing_here_compiles_but_says_it_is_unverified(private_storage):
    body = _compile("import no_such_lib_n2a\n" + FN).json()
    assert body["status"] == "success"
    assert body["import_validation"]["status"] == "unverified" and body["import_validation"]["code"] == "missing_dependency"
    assert "NOT verified" in body["message"]


@pytest.mark.parametrize("detail", [
    "Compiled app failed to import: ModuleNotFoundError: No module named 'notebook_app.app'",
    "Compiled app did not answer GET /health within 30 seconds",
    "Could not start the smoke test: [Errno 13] Permission denied",
    "Compiled app exited with status -9 before answering GET /health",
])
def test_a_check_that_could_not_run_rejects_the_compile(private_storage, monkeypatch, detail):
    monkeypatch.setattr(upload, "_run_compile_smoke_test", lambda *a, **k: {"passed": False, "status_code": None, "detail": detail})
    reply = _compile(FN)
    assert reply.status_code == 422 and reply.json()["error"] == "import_validation_unavailable"
    assert reply.json()["import_validation"]["status"] == "unavailable"
    assert not (private_storage / "generated" / "app.py").exists()


def test_an_accepted_import_failure_is_recorded(private_storage):
    body = _compile("x = 1 / 0\n" + FN, allow_import_errors=True).json()
    assert body["status"] == "success" and body["import_validation"]["status"] == "failed"


def test_classification(tmp_path):
    def status(detail, code=None):
        return import_validation({"passed": False, "status_code": code, "detail": detail}, tmp_path, "notebook_app")["status"]

    assert import_validation({"passed": True}, tmp_path)["status"] == "passed"
    assert status("Compiled app failed to import: ZeroDivisionError: division by zero") == "failed"
    assert status("Compiled app failed to import: FileNotFoundError: data.csv") == "unverified"
    assert status("Compiled app failed to import: ModuleNotFoundError: No module named 'torch.nn'") == "unverified"
    assert import_validation(None, tmp_path)["status"] == "unavailable"


def test_the_cli_says_when_the_import_was_not_verified(tmp_path):
    (tmp_path / "nb.ipynb").write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": "import no_such_lib_n2a\n" + FN}]}))
    result = subprocess.run([sys.executable, "-m", "backend.cli", "compile", "nb.ipynb", "--output", "app", "--no-resolve-versions"],
                            cwd=tmp_path, env=dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parent.parent)),
                            capture_output=True, text=True, timeout=180)
    assert result.returncode == 0 and "NOT verified here: the library 'no_such_lib_n2a'" in result.stderr


def test_the_check_runs_when_compiled_apps_are_hidden_from_notebook_code(private_storage, monkeypatch):
    """The dashboard's image hides its storage from notebooks; that must not hide the app under test from its check."""
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_HIDE_STORAGE", "1")
    monkeypatch.setenv("NOTEBOOK_API_UPLOAD_DIR", str(private_storage / "uploads"))
    monkeypatch.setenv("NOTEBOOK_API_GENERATED_DIR", str(private_storage / "generated"))
    good = _compile(FN)
    assert good.status_code == 200 and good.json()["import_validation"]["status"] == "passed", good.json()


@pytest.mark.parametrize("hidden", [True, False])
def test_only_an_app_the_check_cannot_read_is_copied(private_storage, monkeypatch, hidden):
    app_dir = private_storage / "generated"
    app_dir.mkdir()
    (app_dir / "app.py").write_text("x = 1\n")
    (app_dir / ".env").write_text("SECRET=1\n")
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_HIDE_STORAGE", "1" if hidden else "0")
    monkeypatch.setenv("NOTEBOOK_API_GENERATED_DIR", str(app_dir))
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    staged = upload._stage_app_for_confined_child(str(app_dir))
    if not hidden:
        assert staged is None
        return
    assert sorted(p.name for p in Path(staged[1]).iterdir()) == ["app.py"]
    shutil.rmtree(staged[0])
