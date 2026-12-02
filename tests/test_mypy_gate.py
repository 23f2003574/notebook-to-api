"""The security-critical modules are type-checked against a baseline that can shrink but not grow."""
import importlib.util
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path
import pytest
pytestmark = pytest.mark.invariant  # repository contract: run by the CI invariants job and scripts/preflight.py

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("check_mypy_baseline", ROOT / "scripts/check_mypy_baseline.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)

MAX_BASELINE_ERRORS = 3  # lower this when errors are fixed; raising it needs a reviewed change to this line


def test_the_baseline_has_not_grown():
    baseline = gate.load_baseline()
    assert sum(baseline.values()) <= MAX_BASELINE_ERRORS


def test_every_floor_module_is_type_checked():
    config = (ROOT / "pyproject.toml").read_text()
    for module in json.loads((ROOT / "coverage_floors.json").read_text()):
        assert f'"{module}"' in config.split("[tool.mypy]")[1], module
    section = config.split("[tool.mypy]")[1]
    assert "check_untyped_defs = true" in section and "ignore_errors" not in section


def test_a_new_error_fails_and_a_fixed_one_must_leave_the_baseline():
    baseline = Counter({("a.py", "arg-type", "bad"): 1})
    assert gate.compare(Counter({("a.py", "arg-type", "bad"): 1}), baseline) == ([], [])
    new, gone = gate.compare(Counter({("a.py", "arg-type", "bad"): 2, ("b.py", "assignment", "worse"): 1}), baseline)
    assert len(new) == 2 and gone == []
    assert gate.compare(Counter(), baseline) == ([], ["a.py: bad [arg-type]"])


def test_mypy_output_is_parsed_by_file_code_and_message_not_line():
    out = "backend/x.py:10: error: Incompatible types in assignment  [assignment]\nbackend/x.py:99: error: Incompatible types in assignment  [assignment]\n"
    assert gate.parse(out) == Counter({("backend/x.py", "assignment", "Incompatible types in assignment"): 2})


def test_the_real_check_passes_on_the_repository():
    done = subprocess.run([sys.executable, "scripts/check_mypy_baseline.py"], cwd=ROOT, capture_output=True, text=True)
    assert done.returncode == 0, done.stdout


def test_an_injected_type_error_in_an_unannotated_function_is_caught(tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text("def f(x):\n    value: int = 'text'\n    return value\n")
    done = subprocess.run([sys.executable, "-m", "mypy", "--cache-dir", str(tmp_path / "cache"), "--config-file", str(ROOT / "pyproject.toml"), "--no-error-summary",
                           "--explicit-package-bases", str(bad)], cwd=ROOT, capture_output=True, text=True)
    assert "bad.py:2: error" in done.stdout and "[assignment]" in done.stdout
