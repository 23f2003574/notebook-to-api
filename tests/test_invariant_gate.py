"""CI and the local gate run one marker-selected invariant set, and no invariant can silently drop out of it."""
import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.invariant  # repository contract: run by the CI invariants job and scripts/preflight.py

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from scripts import preflight  # noqa: E402

INVENTORY = ROOT / "tests" / "invariant_inventory.txt"
WORKFLOW = (ROOT / ".github" / "workflows" / "tests.yml").read_text()


def _inventory():
    return {line.strip() for line in INVENTORY.read_text().splitlines() if line.strip() and not line.startswith("#")}


def _marked_files():
    marked = set()
    for path in sorted((ROOT / "tests").glob("test_*.py")):
        tree = ast.parse(path.read_text())
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "pytestmark" for t in node.targets) \
                    and "invariant" in ast.unparse(node.value):
                marked.add(f"tests/{path.name}")
    return marked


def test_the_marker_is_registered():
    assert "invariant:" in (ROOT / "pytest.ini").read_text()


def test_the_marked_files_are_exactly_the_inventory():
    assert _marked_files() == _inventory(), "a file lost or gained the invariant marker: update tests/invariant_inventory.txt"


def test_omitting_the_marker_from_an_invariant_is_detected(tmp_path):
    expected = _inventory()
    assert "tests/test_no_constant_return_modules.py" in expected
    assert expected - (_marked_files() - {"tests/test_no_constant_return_modules.py"}) == {"tests/test_no_constant_return_modules.py"}


def test_the_constant_return_invariant_is_in_the_selected_set():
    collected = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
                                *preflight.INVARIANT_SELECTION], cwd=ROOT, capture_output=True, text=True).stdout
    for needed in ("test_no_constant_return_modules.py", "test_no_new_unwired_modules.py", "test_requirements_lock.py",
                   "test_workflow_permissions.py", "test_invariant_gate.py"):
        assert needed in collected
    assert "pip_installs" not in collected


def test_ci_and_the_local_gate_select_the_same_tests():
    selection = " ".join(preflight.INVARIANT_SELECTION).replace("not pip_installs", '"not pip_installs"')
    assert f"pytest -q {selection}" in WORKFLOW
    assert not re.search(r"pytest -q \\\n\s+tests/test_", WORKFLOW)  # no second, hand-kept list


def test_the_local_gate_runs_the_commands_ci_runs():
    names = {name: " ".join(cmd) for name, cmd in preflight.gates("sbom.json", "coverage.json")}
    assert "ruff check backend tests" in names["lint"] and "ruff check backend tests" in WORKFLOW
    assert "scripts/lock_requirements.py --check" in names["locks"] and "scripts/lock_requirements.py --check" in WORKFLOW
    assert "scripts/check_mypy_baseline.py" in names["mypy"] and "scripts/check_mypy_baseline.py" in WORKFLOW
    assert "scripts/generate_platform_sbom.py" in names["sbom"] and "scripts/generate_platform_sbom.py" in WORKFLOW
    assert "scripts/check_coverage_floors.py coverage.json" in names["coverage"]
    assert [n for n in names] == ["lint", "locks", "mypy", "invariants", "sbom", "coverage"]


def test_the_gate_exits_nonzero_when_any_gate_fails_and_zero_when_all_pass():
    ran = []

    def fake(failing):
        def run(command, cwd=None):
            ran.append(command)
            return subprocess.CompletedProcess(command, 1 if any(f in " ".join(command) for f in failing) else 0)
        return run

    assert preflight.main(["--no-sbom"], run=fake([])) == 0
    assert preflight.main(["--no-sbom"], run=fake(["check_mypy_baseline"])) == 1
    assert len(ran) == 8  # every gate still runs after one fails, so all failures are reported at once


def test_the_gate_does_not_modify_the_repository():
    before = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True).stdout
    assert preflight.main(["--no-sbom"], run=lambda command, cwd=None: subprocess.CompletedProcess(command, 0)) == 0
    after = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True).stdout
    assert before == after
    source = (ROOT / "scripts" / "preflight.py").read_text()
    for forbidden in ("--fix", "--update", "git commit", "git add", "pip install"):
        assert forbidden not in source.replace("pip install --require-hashes", "")
