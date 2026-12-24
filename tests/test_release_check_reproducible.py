"""release-check --reproducible adds verify-reproducible as a stage; without the flag that stage is not_run."""
import json
import os
import subprocess
import sys
from pathlib import Path

from backend import release_check as rc
from tests.live_service import write_notebook

ROOT = Path(__file__).resolve().parent.parent
GOOD = "def add(a: int, b: int) -> int:\n    return a + b\n"


def _stage(outcome):
    return next(s for s in outcome["stages"] if s["stage"] == "reproducible")


def test_a_reproducible_notebook_passes_the_stage_from_the_cli(tmp_path):
    write_notebook(tmp_path / "nb.ipynb", GOOD)
    env = {**os.environ, "PYTHONPATH": str(ROOT), "NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES": "0"}
    run = subprocess.run([sys.executable, "-m", "backend.cli", "release-check", "nb.ipynb", "--output", "app", "--skip-live",
                          "--reproducible", "--json"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=900)
    stage = _stage(json.loads(run.stdout))
    assert run.returncode == 0 and stage["status"] == "passed", run.stdout + run.stderr
    assert "byte-identical" in stage["message"]


def test_without_the_flag_the_stage_is_not_run(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES", "0")
    write_notebook(tmp_path / "nb.ipynb", GOOD)
    stage = _stage(rc.release_check(str(tmp_path / "nb.ipynb"), str(tmp_path / "app"), live=False))
    assert stage["status"] == "not_run" and stage["code"] == "not_requested"


def test_a_build_that_differs_or_leaves_out_inputs_fails(monkeypatch):
    answers = iter([{"status": "differs", "differing": ["app.py"]},
                    {"status": "incomplete", "omitted_inputs": [{"input": "data.csv", "reason": "read at a computed path"}]}])
    monkeypatch.setattr(rc, "_cli", lambda *a, **k: subprocess.CompletedProcess(a, 1, json.dumps(next(answers)), ""))
    differs = rc._reproducible_stage("nb.ipynb", True, False)
    incomplete = rc._reproducible_stage("nb.ipynb", True, False)
    assert differs["status"] == "failed" and differs["code"] == "not_reproducible" and "app.py" in differs["message"]
    assert incomplete["status"] == "failed" and incomplete["code"] == "inputs_not_shipped" and "data.csv" in incomplete["message"]
