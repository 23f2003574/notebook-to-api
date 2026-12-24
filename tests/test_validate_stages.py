"""`validate` reports which stages ran, and cannot call a notebook verified when one did not."""
import json

import pytest
import os
import subprocess
import sys
from pathlib import Path

from backend.validation_stages import verification

ROOT = str(Path(__file__).resolve().parent.parent)


def _run(tmp_path, source, *flags):
    cell = {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": source}
    nb = tmp_path / "n.ipynb"
    nb.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [cell]}))
    env = {**{k: v for k, v in os.environ.items() if not k.startswith(("NOTEBOOK_API_", "PYTEST"))},
           "NOTEBOOK_API_ISOLATE_EXECUTION": "1", "PYTHONPATH": ROOT}
    r = subprocess.run([sys.executable, "-W", "ignore", "-m", "backend.cli", "validate", str(nb), "--json", *flags],
                       capture_output=True, text=True, timeout=300, cwd=ROOT, env=env)
    return r.returncode, json.loads(r.stdout)


def test_static_pass_alone_is_partial_and_names_the_stage_not_run(tmp_path):
    code, out = _run(tmp_path, "def f(a: int) -> int:\n    return a\n", "--static-only")
    assert code == 0 and out["status"] == "pass" and out["verification"] == "partial"
    assert {s["stage"]: s["status"] for s in out["stages"]} == {"static_inspection": "passed", "notebook_dependencies": "passed",
                                                          "sandbox_import": "not_run"}


def test_checked_healthy_notebook_is_verified(tmp_path):
    code, out = _run(tmp_path, "def f(a: int) -> int:\n    return a\n", "--check-imports")
    assert code == 0 and out["verification"] == "verified", out


@pytest.mark.skipif(not __import__("backend.runtime.isolated_execution", fromlist=["x"]).landlock_available(), reason="needs Landlock write confinement")
def test_sandbox_write_fails_validation_with_the_location(tmp_path):
    code, out = _run(tmp_path, "import os\nos.makedirs('n2a_probe_dir', exist_ok=True)\ndef f(a: int) -> int:\n    return a\n",
                     "--check-imports")
    assert code == 2 and out["status"] == "fail" and out["verification"] == "failed"
    stage = out["stages"][-1]
    assert stage["status"] == "failed" and "makedirs" in stage["detail"]


def test_missing_library_is_unverified_not_passed(tmp_path):
    code, out = _run(tmp_path, "import no_such_lib_n2a\ndef f(a: int) -> int:\n    return a\n", "--check-imports")
    assert out["stages"][-1]["status"] == "unverified" and out["verification"] == "partial" and code == 1


def test_verification_rules():
    assert verification([{"status": "passed"}, {"status": "unavailable"}]) == "partial"
    assert verification([{"status": "failed"}, {"status": "passed"}]) == "failed"
    assert verification([{"status": "passed"}]) == "verified"
