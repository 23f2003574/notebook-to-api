"""Plain `validate` imports the notebook inside the execution sandbox, so it agrees with `compile` and the runtime."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from backend.runtime.isolated_execution import landlock_available

ROOT = str(Path(__file__).resolve().parent.parent)
FN = "def f(a: int) -> int:\n    return a\n"


def _validate(tmp_path, source, *flags):
    cell = {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": source}
    nb = tmp_path / "n.ipynb"
    nb.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [cell]}))
    env = {**{k: v for k, v in os.environ.items() if not k.startswith(("NOTEBOOK_API_", "PYTEST"))},
           "NOTEBOOK_API_ISOLATE_EXECUTION": "1", "PYTHONPATH": ROOT}
    # The repository root is read-only inside the sandbox (unlike /tmp), like a deployed app's working directory.
    r = subprocess.run([sys.executable, "-W", "ignore", "-m", "backend.cli", "validate", str(nb), "--json", *flags],
                       capture_output=True, text=True, timeout=300, cwd=ROOT, env=env)
    return r.returncode, json.loads(r.stdout)


def _imports(out):
    return next(s for s in out["stages"] if s["stage"] == "sandbox_import")


@pytest.mark.skipif(not landlock_available(), reason="needs Landlock write confinement")
def test_plain_validate_lets_a_relative_write_land_in_scratch_and_reports_an_absolute_one_unverified(tmp_path):
    code, out = _validate(tmp_path, "import os\nos.makedirs('n2a_validate_probe', exist_ok=True)\n" + FN)
    assert code == 0 and _imports(out)["status"] == "passed"
    assert not os.path.exists(os.path.join(ROOT, "n2a_validate_probe"))  # it went to the private scratch folder
    code, out = _validate(tmp_path, "import os\nos.makedirs('/n2a_validate_probe', exist_ok=True)\n" + FN)
    assert _imports(out)["status"] == "unverified" and "line 2" in _imports(out)["detail"] and not os.path.exists("/n2a_validate_probe")


def test_plain_validate_verifies_a_healthy_notebook(tmp_path):
    code, out = _validate(tmp_path, "TABLE = {'a': 1}\n" + FN)
    assert code == 0 and out["verification"] == "verified" and _imports(out)["status"] == "passed"


def test_a_missing_library_is_reported_unverified_without_failing(tmp_path):
    code, out = _validate(tmp_path, "import no_such_lib_n2a\n" + FN)
    assert code == 0 and _imports(out)["status"] == "unverified" and out["verification"] == "partial"


def test_static_only_skips_the_import_and_never_claims_verification(tmp_path):
    code, out = _validate(tmp_path, "x = 1 / 0\n" + FN, "--static-only")
    assert code == 0 and _imports(out)["status"] == "not_run" and out["verification"] == "partial"


def test_an_import_that_raises_fails_validation(tmp_path):
    code, out = _validate(tmp_path, "x = 1 / 0\n" + FN)
    assert code == 2 and "ZeroDivisionError" in _imports(out)["detail"]
