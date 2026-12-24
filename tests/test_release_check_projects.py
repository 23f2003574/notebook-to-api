"""release-check on a folder of notebooks compiles the project and runs every release stage for each service."""
import json
import os
import subprocess
import sys
from pathlib import Path

from backend import release_check as rc
from tests.live_service import write_notebook

ROOT = Path(__file__).resolve().parent.parent


def _folder(tmp_path, **notebooks):
    folder = tmp_path / "notebooks"
    for name, cells in notebooks.items():
        write_notebook(folder / f"{name}.ipynb", *cells)
    return folder


def test_every_service_of_the_folder_is_released(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES", "0")
    folder = _folder(tmp_path, alpha=["def ping(n: int) -> int:\n    return n\n"], beta=["def pong(s: str) -> str:\n    return s\n"])
    outcome = rc.release_check(str(folder), str(tmp_path / "proj"), live=False)
    stages = {s["stage"]: s["status"] for s in outcome["stages"]}
    assert outcome["status"] == "passed", outcome
    assert stages["compile_project"] == "passed"
    for service in ("alpha", "beta"):
        assert stages[f"{service}: validate_project"] == "passed" and stages[f"{service}: preflight"] == "passed"
        assert stages[f"{service}: live_contract"] == "not_run"  # skipped, so never reported as passed


def test_live_stages_run_per_service_from_the_cli(tmp_path):
    folder = _folder(tmp_path, alpha=["def ping(n: int) -> int:\n    return n\n"])
    env = {**os.environ, "PYTHONPATH": str(ROOT), "NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES": "0"}
    run = subprocess.run([sys.executable, "-m", "backend.cli", "release-check", str(folder), "--output", str(tmp_path / "proj"), "--json"],
                         cwd=tmp_path, env=env, capture_output=True, text=True, timeout=900)
    outcome = json.loads(run.stdout)
    stages = {s["stage"]: s for s in outcome["stages"]}
    assert run.returncode == 0 and outcome["status"] == "passed", run.stdout + run.stderr
    assert stages["alpha: live_contract"]["status"] == "passed" and stages["alpha: sdk_python"]["status"] == "passed"


def test_a_service_that_does_not_compile_fails_the_release(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES", "0")
    folder = _folder(tmp_path, good=["def ping(n: int) -> int:\n    return n\n"], bad=["x = 1 / 0\n", "def f(n: int) -> int:\n    return n\n"])
    outcome = rc.release_check(str(folder), str(tmp_path / "proj"), live=False)
    stages = {s["stage"]: s["status"] for s in outcome["stages"]}
    assert outcome["status"] == "failed" and stages["compile_project"] == "failed" and stages["bad: compile"] == "failed"
    assert stages["bad: validate_project"] == "not_run" and stages["good: validate_project"] == "passed"


def test_an_empty_folder_is_not_a_pass(tmp_path):
    (tmp_path / "empty").mkdir()
    outcome = rc.release_check(str(tmp_path / "empty"), str(tmp_path / "proj"), live=False)
    assert outcome["status"] == "failed" and [s["stage"] for s in outcome["stages"]] == ["compile_project"]
