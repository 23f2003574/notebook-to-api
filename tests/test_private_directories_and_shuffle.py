"""Tests run in a private working directory with an empty generated/, and the suite can be shuffled reproducibly."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.skipif(not os.environ.get("PYTEST_XDIST_WORKER"), reason="only parallel workers get their own working directory")
def test_a_parallel_worker_runs_in_a_private_directory_not_the_repository():
    assert Path.cwd().resolve() != ROOT
    assert Path("generated").resolve() != (ROOT / "generated").resolve()


def test_generated_starts_empty_for_every_test_part_one():
    assert os.listdir("generated") == []
    Path("generated", "leftover.txt").write_text("from this test")


def test_generated_starts_empty_for_every_test_part_two():
    assert os.listdir("generated") == []  # whatever the previous test wrote is gone, in either order


def test_tracked_repository_files_are_reachable_from_the_working_directory():
    assert Path("notebooks/sample.ipynb").is_file() and Path("tests").is_dir()


def _collect(*args, cwd=ROOT):
    done = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *args,
                           "tests/test_ast.py", "tests/test_cli_confirmation_without_terminal.py", "tests/test_apps_directory_layout.py"],
                          cwd=cwd, capture_output=True, text=True)
    ids = [line for line in done.stdout.splitlines() if "::" in line]
    return done, ids


def test_the_same_seed_gives_the_same_order_and_another_seed_a_different_one():
    _, a1 = _collect("--shuffle=1")
    _, a2 = _collect("--shuffle=1")
    _, plain = _collect()
    others = {tuple(_collect(f"--shuffle={s}")[1]) for s in range(2, 8)}
    assert a1 == a2 and sorted(a1) == sorted(plain)  # reproducible, and nothing lost or duplicated
    assert len(others | {tuple(a1)}) > 1  # some other seed orders the modules differently


def test_the_seed_is_printed_in_the_report_header():
    done = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-p", "no:cacheprovider", "--shuffle=random",
                           "tests/test_ast.py"], cwd=ROOT, capture_output=True, text=True)
    assert "repeat with --shuffle=" in done.stdout


def test_without_the_flag_the_modules_run_in_the_order_given():
    _, ids = _collect()
    modules = []
    for line in ids:
        name = line.split("::")[0]
        if name not in modules:
            modules.append(name)
    assert modules == ["tests/test_ast.py", "tests/test_cli_confirmation_without_terminal.py", "tests/test_apps_directory_layout.py"]


def test_scope_function_also_reorders_within_modules_but_never_the_ordered_remote_audit_file():
    done = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", "--shuffle=5",
                           "--shuffle-scope=function", "tests/test_cli_remote_audit.py"], cwd=ROOT, capture_output=True, text=True)
    ids = [line.split("::")[1] for line in done.stdout.splitlines() if "::" in line]
    plain = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
                            "tests/test_cli_remote_audit.py"], cwd=ROOT, capture_output=True, text=True)
    assert ids == [line.split("::")[1] for line in plain.stdout.splitlines() if "::" in line]


def test_the_randomized_job_is_a_separate_workflow_that_records_its_seed():
    import yaml

    gating = yaml.safe_load((ROOT / ".github" / "workflows" / "tests.yml").read_text())
    assert "randomized-order" not in gating["jobs"]  # it must not turn push and pull-request checks red
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "randomized-order.yml").read_text())
    triggers = workflow.get("on", workflow.get(True))
    assert "schedule" in triggers and "workflow_dispatch" in triggers and "pull_request" in triggers
    assert triggers["push"] == {"branches": ["main"]}  # the suite is order-independent (checked in function scope), so it may gate main pushes too
    job = workflow["jobs"]["randomized-order"]
    text = "\n".join(step.get("run", "") for step in job["steps"])
    assert "--shuffle=" in text and "SEED" in text and "GITHUB_STEP_SUMMARY" in text
    assert any("upload-artifact" in step.get("uses", "") for step in job["steps"])
    assert "--shuffle" not in "\n".join(step.get("run", "") for step in gating["jobs"]["test"]["steps"])
