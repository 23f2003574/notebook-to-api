"""A release check that could not verify every endpoint says so: it is "incomplete", never a clean "passed"."""
from backend.release_check import _verdict, release_check
from tests.live_service import write_notebook


def _stage(status):
    return {"stage": "x", "status": status}


def test_the_verdict_ranks_failed_above_incomplete_above_passed():
    assert _verdict([_stage("passed"), _stage("not_run")]) == "passed"  # not requested or not runnable here is reported separately
    assert _verdict([_stage("passed"), _stage("unverified")]) == "incomplete"
    assert _verdict([_stage("unverified"), _stage("failed")]) == "failed"


def test_an_endpoint_with_no_sample_input_makes_every_live_stage_unverified(tmp_path):
    nb = write_notebook(tmp_path / "nb.ipynb", "def g(n: int) -> int:\n    return n + 1\n", "def f(df):\n    return df.fillna(0)\n")
    outcome = release_check(str(nb), str(tmp_path / "out"))
    assert outcome["status"] == "incomplete"
    stages = {s["stage"]: s for s in outcome["stages"]}
    for name in ("live_contract", "sdk_python", "sdk_python_async"):
        assert stages[name]["status"] == "unverified" and "/f" in stages[name]["message"], stages[name]
    assert stages["compile"]["status"] == "passed"


def test_a_fully_verified_service_still_passes(tmp_path):
    nb = write_notebook(tmp_path / "nb.ipynb", "def g(n: int) -> int:\n    return n + 1\n")
    outcome = release_check(str(nb), str(tmp_path / "out"))
    assert outcome["status"] == "passed", outcome["stages"]


def test_the_cli_exits_2_for_an_incomplete_release_unless_told_to_allow_it(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    nb = write_notebook(tmp_path / "nb.ipynb", "def g(n: int) -> int:\n    return n + 1\n", "def f(df):\n    return df.fillna(0)\n")
    env = {**{k: v for k, v in os.environ.items() if not k.startswith(("NOTEBOOK_API_", "PYTEST", "COVERAGE"))}, "PYTHONPATH": str(root)}
    base = [sys.executable, "-W", "ignore", "-m", "backend.cli", "release-check", str(nb), "--output", str(tmp_path / "out"), "--json"]
    strict = subprocess.run(base, cwd=root, env=env, capture_output=True, text=True, timeout=600)
    assert strict.returncode == 2, strict.stdout[-500:] + strict.stderr[-500:]
    allowed = subprocess.run([*base, "--allow-incomplete"], cwd=root, env=env, capture_output=True, text=True, timeout=600)
    assert allowed.returncode == 0, allowed.stdout[-500:] + allowed.stderr[-500:]
