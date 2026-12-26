"""A top-level relative write lands in a private scratch folder; one the sandbox refuses by absolute path is reported as not verified."""
import json

import pytest
import os
import subprocess
import sys
from pathlib import Path

from backend.compiler import notebook_import_failure

ROOT = str(Path(__file__).resolve().parent.parent)
RELATIVE = {"passed": False, "status_code": 503,
            "detail": "Notebook cannot be imported (notebook_error): PermissionError: [Errno 13] Permission denied: 'n2a_sandbox_dir'"}
ABSOLUTE = {"passed": False, "status_code": 503,
            "detail": "Notebook cannot be imported (notebook_error): PermissionError: [Errno 13] Permission denied: '/run/secrets/key'"}


def test_a_refused_relative_write_is_a_notebook_failure(tmp_path):
    assert notebook_import_failure(RELATIVE, str(tmp_path)) is True


def test_a_refused_absolute_path_stays_unverified(tmp_path):
    assert notebook_import_failure(ABSOLUTE, str(tmp_path)) is False


def _nb(path, source):
    cell = {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": source}
    path.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [cell]}))


def _compile(nb, out):
    return subprocess.run([sys.executable, "-W", "ignore", "-m", "backend.cli", "compile", str(nb), "--output", str(out),
                           "--no-resolve-versions"], capture_output=True, text=True, timeout=300, cwd=ROOT,
                          env={**{k: v for k, v in os.environ.items() if not k.startswith(("NOTEBOOK_API_", "PYTEST", "COVERAGE"))},
                                "NOTEBOOK_API_ISOLATE_EXECUTION": "1",
                                "PYTHONPATH": str(Path(__file__).resolve().parent.parent)})


@pytest.mark.skipif(not __import__("backend.runtime.isolated_execution", fromlist=["x"]).landlock_available(), reason="needs Landlock write confinement")
def test_compile_lets_a_top_level_relative_write_land_in_scratch_and_leaves_nothing_behind(tmp_path):
    nb = tmp_path / "w.ipynb"
    _nb(nb, "import os\nos.makedirs('n2a_sandbox_dir', exist_ok=True)\nopen('n2a_sandbox_file.csv', 'w').write('a\\n1\\n')\ndef f(a: int) -> int:\n    return a\n")
    r = _compile(nb, tmp_path / "out")
    assert r.returncode == 0, r.stdout + r.stderr
    assert not any(os.path.exists(os.path.join(where, name)) for where in (ROOT, str(tmp_path), str(tmp_path / "out"))
                   for name in ("n2a_sandbox_dir", "n2a_sandbox_file.csv"))


def test_compile_reports_a_write_to_an_absolute_path_outside_the_sandbox_as_not_verified(tmp_path):
    nb = tmp_path / "w.ipynb"
    _nb(nb, "import os\nos.makedirs('/n2a_sandbox_dir', exist_ok=True)\ndef f(a: int) -> int:\n    return a\n")
    r = _compile(nb, tmp_path / "out")
    assert r.returncode == 0, r.stdout + r.stderr  # it may be a deployment-only mount
    assert "NOT verified" in r.stderr and "line 2" in r.stderr and not os.path.exists("/n2a_sandbox_dir")


def test_compile_accepts_read_only_initialisation(tmp_path):
    nb = tmp_path / "ok.ipynb"
    _nb(nb, "import os\nTABLE = {'a': os.getcwd() != ''}\ndef f(a: int) -> int:\n    return a\n")
    assert _compile(nb, tmp_path / "out").returncode == 0
