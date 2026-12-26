"""An import-time failure of the notebook must fail `compile --smoke-test` and /ready."""
import json
import os
import subprocess
import time
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FN = "def f(x: int) -> int:\n    return x\n"


def _nb(path, source):
    path.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": source}]}))


def _run(args, cwd, code=None):
    env = dict(os.environ, PYTHONPATH=str(PROJECT_ROOT), NOTEBOOK_API_ISOLATE_EXECUTION="1")
    cmd = [sys.executable, "-m", "backend.cli", *args] if code is None else [sys.executable, "-c", code]
    return subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True, timeout=120)


def _smoke(tmp_path, source):
    nb = tmp_path / "nb.ipynb"
    _nb(nb, source)
    return _run(["compile", str(nb), "--output", "built", "--smoke-test", "--no-resolve-versions"], tmp_path)


def _ready(tmp_path):
    code = (
        "import warnings;warnings.simplefilter('ignore')\n"
        "from backend.compiler import ensure_package_alias\n"
        "import sys,importlib,json;sys.path.insert(0,'.');ensure_package_alias('built','built')\n"
        "from fastapi.testclient import TestClient\n"
        "r=TestClient(importlib.import_module('built.app').app).get('/ready')\n"
        "print(json.dumps([r.status_code,r.json()]))"
    )
    out = _run([], tmp_path, code)
    return json.loads(out.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("source,category,needle", [
    ("x = 1 / 0\n\n" + FN, "notebook_error", "ZeroDivisionError"),
    ("x = open('/nonexistent/missing.csv').read()\n\n" + FN, "notebook_error", "FileNotFoundError"),
    ("import no_such_dependency_xyz\n\n" + FN, None, "no_such_dependency_xyz"),
])
def test_import_failure_fails_smoke_test_and_readiness(tmp_path, source, category, needle):
    proc = _smoke(tmp_path, source)
    assert "Smoke test: FAILED" in proc.stdout, proc.stdout + proc.stderr
    assert needle in proc.stdout
    if category is None:  # a missing top-level import already fails when the app itself loads
        return
    assert f"({category})" in proc.stdout
    status, body = _ready(tmp_path)
    assert status == 503 and body["reason"] == "notebook_import_failed"
    assert body["import_error"]["category"] == category


def test_import_failure_is_attributed_to_the_source_line(tmp_path):
    proc = _smoke(tmp_path, "y = 2\nx = 1 / 0\n\n" + FN)
    assert "(notebook cell 1, line 2)" in proc.stdout, proc.stdout


def test_import_timeout_is_reported_and_child_is_reaped(tmp_path):
    nb = tmp_path / "nb.ipynb"
    _nb(nb, "import time\ntime.sleep(60)\n\n" + FN)
    env = dict(os.environ, PYTHONPATH=str(PROJECT_ROOT), NOTEBOOK_API_ISOLATE_EXECUTION="1", NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS="1")
    proc = subprocess.run([sys.executable, "-m", "backend.cli", "compile", str(nb), "--output", "built",
                           "--smoke-test", "--no-resolve-versions"], cwd=str(tmp_path), env=env,
                          capture_output=True, text=True, timeout=120)
    assert "(timeout)" in proc.stdout, proc.stdout + proc.stderr
    for _ in range(50):  # the reaped child takes a moment to leave the table on a loaded machine
        leftover = subprocess.run(["pgrep", "-f", "time.sleep\\(60\\)"], capture_output=True, text=True)
        if leftover.stdout.strip() == "":
            break
        time.sleep(0.1)
    assert leftover.stdout.strip() == ""


def test_healthy_notebook_stays_ready(tmp_path):
    proc = _smoke(tmp_path, FN)
    assert "Smoke test: passed" in proc.stdout, proc.stdout + proc.stderr
    status, body = _ready(tmp_path)
    assert status == 200 and body["status"] == "ready"


def _plain(tmp_path, source, *extra):
    nb = tmp_path / "nb.ipynb"
    _nb(nb, source)
    return _run(["compile", str(nb), "--output", "built", "--no-resolve-versions", *extra], tmp_path)


def test_plain_compile_fails_on_an_import_error_and_names_its_location(tmp_path):
    result = _plain(tmp_path, "x = 1/0\n" + FN)
    assert result.returncode == 1
    assert "ZeroDivisionError" in result.stdout and "code cell 1, line 1" in result.stdout


def test_plain_compile_of_a_healthy_notebook_succeeds(tmp_path):
    assert _plain(tmp_path, FN).returncode == 0


def test_allow_import_errors_lets_the_compile_finish(tmp_path):
    assert _plain(tmp_path, "x = 1/0\n" + FN, "--allow-import-errors").returncode == 0


def test_a_required_environment_variable_or_data_file_does_not_fail_the_compile(tmp_path):
    env_nb = _plain(tmp_path, "import os\nTOKEN = os.environ['NB_NOT_SET_ANYWHERE']\n" + FN)
    assert env_nb.returncode == 0, env_nb.stdout + env_nb.stderr
    data_nb = _plain(tmp_path, "DATA = open('missing-data.csv').read()\n" + FN)
    assert data_nb.returncode == 0, data_nb.stdout + data_nb.stderr


def test_compile_json_output_stays_parseable_when_the_import_probe_runs(tmp_path):
    result = _plain(tmp_path, FN, "--json")
    assert result.returncode == 0
    assert json.loads(result.stdout)["functions"]
