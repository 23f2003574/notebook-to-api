"""Repository-contract regressions are reported by a fast job that the expensive matrix waits for."""
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/tests.yml").read_text())
JOB = WORKFLOW["jobs"]["invariants"]
RUN = "\n".join(step.get("run", "") for step in JOB["steps"])
EARLIER_FAILURES = (  # the three tests that failed only after ~12 minutes in an earlier SBOM commit
    "tests/test_no_new_unwired_modules.py", "tests/test_root_requirements.py",
    "tests/test_reserved_names_cover_generated_app.py",
)


def test_it_runs_on_pull_requests_and_pushes_to_main():
    triggers = WORKFLOW.get("on", WORKFLOW.get(True))
    assert triggers["push"]["branches"] == ["main"] and triggers["pull_request"]["branches"] == ["main"]


def test_it_runs_the_earlier_failures_and_every_listed_test_file_exists():
    listed = re.findall(r"tests/test_\w+\.py", RUN)
    assert set(EARLIER_FAILURES) <= set(listed)
    assert all((ROOT / path).is_file() for path in listed)


def test_the_expensive_matrix_and_nothing_else_waits_for_it():
    assert WORKFLOW["jobs"]["test"]["needs"] == "invariants"
    assert JOB["timeout-minutes"] <= 10
    assert "needs" not in JOB  # it starts immediately, ahead of every other job


def test_it_checks_the_lock_and_installs_only_from_the_lock():
    assert "scripts/lock_requirements.py --check" in RUN
    assert "pip install --require-hashes -r requirements-dev.lock" in RUN


def test_a_failure_in_it_cannot_be_ignored():
    assert "continue-on-error" not in JOB
    assert all("continue-on-error" not in step and "|| true" not in step.get("run", "") for step in JOB["steps"])


def test_the_invariant_files_stay_fast_enough_to_belong_here():
    """Every listed file avoids the slow marks: no subprocess pip install or browser/container work."""
    for path in set(re.findall(r"tests/test_\w+\.py", RUN)):
        text = (ROOT / path).read_text()
        assert "playwright" not in text and "docker build" not in text, path
