"""`release-check` runs the whole lifecycle (compile with the sandbox import, validate-project, preflight, live contract)."""
import json
import os
import subprocess
import sys
from pathlib import Path

from backend.release_check import release_check
from tests.live_service import write_notebook

ROOT = Path(__file__).resolve().parent.parent
STAGES = ["compile", "sandbox_import", "validate_project", "preflight", "live_contract", "sdk_python", "sdk_python_async", "sdk_typescript", "reproducible"]
GOOD = "def add(a: int, b: int) -> int:\n    return a + b\n"


def _run(tmp_path, *args):
    env = {**os.environ, "PYTHONPATH": str(ROOT), "NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES": "0"}
    return subprocess.run([sys.executable, "-m", "backend.cli", "release-check", *args], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=900)


def test_a_good_notebook_passes_every_stage_end_to_end(tmp_path):
    write_notebook(tmp_path / "nb.ipynb", GOOD)
    result = _run(tmp_path, "nb.ipynb", "--output", "app", "--json")
    outcome = json.loads(result.stdout)
    assert result.returncode == 0 and outcome["status"] == "passed", result.stdout + result.stderr
    assert [s["stage"] for s in outcome["stages"]] == STAGES
    by_stage = {s["stage"]: s for s in outcome["stages"]}
    assert all(s["status"] == "passed" for s in outcome["stages"] if s["stage"] not in ("sdk_typescript", "reproducible"))
    assert by_stage["reproducible"]["status"] == "not_run"  # not requested
    assert by_stage["sdk_typescript"]["status"] in ("passed", "not_run")  # not_run only where Node is missing
    assert "1 of 1 endpoint(s) verified" in by_stage["live_contract"]["message"]


def test_a_notebook_that_cannot_import_fails_at_compile_and_nothing_later_is_called_passed(tmp_path):
    write_notebook(tmp_path / "nb.ipynb", "x = 1 / 0\n", GOOD)
    result = _run(tmp_path, "nb.ipynb", "--output", "app", "--json")
    outcome = json.loads(result.stdout)
    assert result.returncode == 1 and outcome["status"] == "failed"
    assert outcome["stages"][0]["status"] == "failed" and {s["status"] for s in outcome["stages"][1:]} == {"not_run"}


def test_a_function_that_breaks_its_contract_fails_the_live_stage(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES", "0")
    write_notebook(tmp_path / "nb.ipynb", "def add(a: int, b: int) -> int:\n    return 'not a number'\n")
    outcome = release_check(str(tmp_path / "nb.ipynb"), str(tmp_path / "app"))
    live = next(s for s in outcome["stages"] if s["stage"] == "live_contract")
    assert outcome["status"] == "failed" and live["stage"] == "live_contract" and live["status"] == "failed"
    assert live["code"] == "live_contract_broken" and "/add" in live["message"]


def test_skipping_the_live_stage_is_reported_as_not_run_and_text_output_says_so(tmp_path):
    write_notebook(tmp_path / "nb.ipynb", GOOD)
    result = _run(tmp_path, "nb.ipynb", "--output", "app", "--skip-live")
    assert result.returncode == 0
    assert "NOT_RUN   live_contract: skipped with --skip-live" in result.stdout
    assert "5 stage(s) not run, so not verified" in result.stdout
